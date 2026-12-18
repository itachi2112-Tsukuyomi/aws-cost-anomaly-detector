"""Stop idle EC2 and RDS instances, and stop/start office-hours resources on a schedule.

Safety rules:

* Opt-in by default: only resources tagged ``auto-stop=true`` are touched
  (``require_opt_in=False`` widens this to every resource not tagged ``auto-stop=false``).
* ``do-not-stop`` (any value) always excludes a resource.
* EC2 instances in Auto Scaling groups or Kubernetes node groups, Spot instances and
  instance-store-backed instances are never stopped (they would be replaced or lost).
* RDS read replicas, primaries that have replicas, Aurora cluster members and
  SQL Server Multi-AZ databases are skipped (AWS does not allow stopping them).
* Dry run is the default; nothing is stopped until ``dry_run=False``.

"Idle" means: at least ``min_datapoints`` hourly CloudWatch datapoints in the
lookback window, the busiest hour's average CPU below ``cpu_threshold`` and, for
EC2, average network traffic below ``network_mb_per_hour``; for RDS, no database
connection in any hour.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class IdleConfig:
    lookback_hours: int = 24
    cpu_threshold: float = 5.0
    network_mb_per_hour: float = 5.0
    min_datapoints: int = 12
    require_opt_in: bool = True
    opt_in_tag: str = "auto-stop"
    exclude_tag: str = "do-not-stop"
    schedule_tag: str = "schedule"
    schedule_value: str = "office-hours"


@dataclass
class Action:
    kind: str  # "ec2" or "rds"
    resource_id: str
    name: str
    action: str  # stopped, would stop, started, would start, skipped, busy, error
    reason: str
    instance_type: str = ""
    metrics: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def tag_eligible(tags: dict[str, str], cfg: IdleConfig) -> tuple[bool, str]:
    if cfg.exclude_tag in tags:
        return False, f"tagged {cfg.exclude_tag}"
    value = tags.get(cfg.opt_in_tag, "").strip().lower()
    if value == "false":
        return False, f"tagged {cfg.opt_in_tag}=false"
    if cfg.require_opt_in and value != "true":
        return False, f"not tagged {cfg.opt_in_tag}=true"
    return True, ""


def _tags(items) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in items or []}


# ---------------------------------------------------------------- EC2


def ec2_skip_reason(inst: dict) -> str:
    tags = _tags(inst.get("Tags"))
    if "aws:autoscaling:groupName" in tags:
        return "member of an Auto Scaling group"
    if "eks:cluster-name" in tags or any(k.startswith("kubernetes.io/cluster/") for k in tags):
        return "Kubernetes node"
    if inst.get("InstanceLifecycle") == "spot":
        return "Spot instance"
    if inst.get("RootDeviceType") != "ebs":
        return "instance-store root volume (cannot be stopped)"
    return ""


def running_instances(ec2) -> list[dict]:
    out = []
    for page in ec2.get_paginator("describe_instances").paginate(Filters=[{"Name": "instance-state-name", "Values": ["running"]}]):
        for res in page["Reservations"]:
            out.extend(res["Instances"])
    return out


def _metric_series(cw, queries: list[dict], start: datetime, end: datetime) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {q["Id"]: [] for q in queries}
    kwargs = {"MetricDataQueries": queries, "StartTime": start, "EndTime": end}
    while True:
        resp = cw.get_metric_data(**kwargs)
        for r in resp["MetricDataResults"]:
            out[r["Id"]].extend(r["Values"])
        if not resp.get("NextToken"):
            return out
        kwargs["NextToken"] = resp["NextToken"]


def _query(qid: str, namespace: str, metric: str, dim: str, value: str, stat: str) -> dict:
    return {
        "Id": qid,
        "MetricStat": {
            "Metric": {"Namespace": namespace, "MetricName": metric, "Dimensions": [{"Name": dim, "Value": value}]},
            "Period": 3600,
            "Stat": stat,
        },
    }


def ec2_idle(cw, instance_id: str, cfg: IdleConfig, now: datetime) -> tuple[bool, str, dict[str, float]]:
    start = now - timedelta(hours=cfg.lookback_hours)
    data = _metric_series(
        cw,
        [
            _query("cpu", "AWS/EC2", "CPUUtilization", "InstanceId", instance_id, "Average"),
            _query("netin", "AWS/EC2", "NetworkIn", "InstanceId", instance_id, "Sum"),
            _query("netout", "AWS/EC2", "NetworkOut", "InstanceId", instance_id, "Sum"),
        ],
        start,
        now,
    )
    cpu = data["cpu"]
    if len(cpu) < cfg.min_datapoints:
        return False, f"only {len(cpu)} hourly CPU datapoints (need {cfg.min_datapoints})", {}
    hours = max(len(cpu), 1)
    net_mb = (sum(data["netin"]) + sum(data["netout"])) / 1e6 / hours
    metrics = {"max_hourly_cpu": round(max(cpu), 2), "avg_cpu": round(sum(cpu) / len(cpu), 2), "network_mb_per_hour": round(net_mb, 2)}
    if max(cpu) >= cfg.cpu_threshold:
        return False, f"CPU peaked at {max(cpu):.1f}%", metrics
    if net_mb >= cfg.network_mb_per_hour:
        return False, f"network {net_mb:.1f} MB/h", metrics
    return True, f"idle {cfg.lookback_hours}h: CPU max {max(cpu):.1f}%, network {net_mb:.2f} MB/h", metrics


# ---------------------------------------------------------------- RDS


def rds_skip_reason(db: dict) -> str:
    if db.get("ReadReplicaSourceDBInstanceIdentifier"):
        return "read replica"
    if db.get("ReadReplicaDBInstanceIdentifiers"):
        return "has read replicas"
    if db.get("DBClusterIdentifier"):
        return "Aurora cluster member (stop the cluster instead)"
    if db.get("Engine", "").startswith("sqlserver") and db.get("MultiAZ"):
        return "SQL Server Multi-AZ"
    return ""


def available_databases(rds) -> list[dict]:
    out = []
    for page in rds.get_paginator("describe_db_instances").paginate():
        out.extend(d for d in page["DBInstances"] if d["DBInstanceStatus"] == "available")
    return out


def rds_idle(cw, db_id: str, cfg: IdleConfig, now: datetime) -> tuple[bool, str, dict[str, float]]:
    start = now - timedelta(hours=cfg.lookback_hours)
    data = _metric_series(
        cw,
        [
            _query("conn", "AWS/RDS", "DatabaseConnections", "DBInstanceIdentifier", db_id, "Maximum"),
            _query("cpu", "AWS/RDS", "CPUUtilization", "DBInstanceIdentifier", db_id, "Average"),
        ],
        start,
        now,
    )
    conn, cpu = data["conn"], data["cpu"]
    if len(conn) < cfg.min_datapoints:
        return False, f"only {len(conn)} hourly datapoints (need {cfg.min_datapoints})", {}
    metrics = {"max_connections": max(conn), "max_hourly_cpu": round(max(cpu), 2) if cpu else 0.0}
    if max(conn) > 0:
        return False, f"{max(conn):.0f} connection(s) in the last {cfg.lookback_hours}h", metrics
    if cpu and max(cpu) >= cfg.cpu_threshold:
        return False, f"CPU peaked at {max(cpu):.1f}%", metrics
    return True, f"no connections for {cfg.lookback_hours}h, CPU max {metrics['max_hourly_cpu']:.1f}%", metrics


# ---------------------------------------------------------------- runs


def stop_idle(ec2, rds, cw, cfg: IdleConfig, dry_run: bool = True, now: datetime | None = None) -> list[Action]:
    """Stop running EC2 instances and available RDS instances that are idle and eligible."""
    now = now or datetime.now(UTC)
    actions: list[Action] = []

    if ec2 is not None:
        for inst in running_instances(ec2):
            iid, tags = inst["InstanceId"], _tags(inst.get("Tags"))
            act = Action("ec2", iid, tags.get("Name", ""), "skipped", "", inst.get("InstanceType", ""))
            ok, why = tag_eligible(tags, cfg)
            skip = why if not ok else ec2_skip_reason(inst)
            if skip:
                act.reason = skip
                actions.append(act)
                continue
            idle, act.reason, act.metrics = ec2_idle(cw, iid, cfg, now)
            if not idle:
                act.action = "busy"
            elif dry_run:
                act.action = "would stop"
            else:
                try:
                    ec2.stop_instances(InstanceIds=[iid])
                    act.action = "stopped"
                except Exception as err:  # keep going; report the failure
                    act.action, act.reason = "error", str(err)
            actions.append(act)

    if rds is not None:
        for db in available_databases(rds):
            db_id, tags = db["DBInstanceIdentifier"], _tags(db.get("TagList"))
            act = Action("rds", db_id, tags.get("Name", ""), "skipped", "", db.get("DBInstanceClass", ""))
            ok, why = tag_eligible(tags, cfg)
            skip = why if not ok else rds_skip_reason(db)
            if skip:
                act.reason = skip
                actions.append(act)
                continue
            idle, act.reason, act.metrics = rds_idle(cw, db_id, cfg, now)
            if not idle:
                act.action = "busy"
            elif dry_run:
                act.action = "would stop"
            else:
                try:
                    rds.stop_db_instance(DBInstanceIdentifier=db_id)
                    act.action = "stopped"
                except Exception as err:
                    act.action, act.reason = "error", str(err)
            actions.append(act)
    return actions


def run_schedule(ec2, rds, cfg: IdleConfig, operation: str, dry_run: bool = True) -> list[Action]:
    """Stop (evening) or start (morning) every resource tagged schedule=office-hours."""
    if operation not in ("stop", "start"):
        raise ValueError("operation must be stop or start")
    want_state = "running" if operation == "stop" else "stopped"
    actions: list[Action] = []
    done = "stopped" if operation == "stop" else "started"
    would = f"would {operation}"

    if ec2 is not None:
        pages = ec2.get_paginator("describe_instances").paginate(
            Filters=[
                {"Name": f"tag:{cfg.schedule_tag}", "Values": [cfg.schedule_value]},
                {"Name": "instance-state-name", "Values": [want_state]},
            ]
        )
        for page in pages:
            for res in page["Reservations"]:
                for inst in res["Instances"]:
                    iid, tags = inst["InstanceId"], _tags(inst.get("Tags"))
                    act = Action(
                        "ec2", iid, tags.get("Name", ""), would, f"{cfg.schedule_tag}={cfg.schedule_value}", inst.get("InstanceType", "")
                    )
                    if cfg.exclude_tag in tags or ec2_skip_reason(inst):
                        act.action, act.reason = "skipped", ec2_skip_reason(inst) or f"tagged {cfg.exclude_tag}"
                    elif not dry_run:
                        try:
                            (ec2.stop_instances if operation == "stop" else ec2.start_instances)(InstanceIds=[iid])
                            act.action = done
                        except Exception as err:
                            act.action, act.reason = "error", str(err)
                    actions.append(act)

    if rds is not None:
        status = "available" if operation == "stop" else "stopped"
        for page in rds.get_paginator("describe_db_instances").paginate():
            for db in page["DBInstances"]:
                tags = _tags(db.get("TagList"))
                if tags.get(cfg.schedule_tag) != cfg.schedule_value or db["DBInstanceStatus"] != status:
                    continue
                db_id = db["DBInstanceIdentifier"]
                act = Action(
                    "rds", db_id, tags.get("Name", ""), would, f"{cfg.schedule_tag}={cfg.schedule_value}", db.get("DBInstanceClass", "")
                )
                if cfg.exclude_tag in tags or rds_skip_reason(db):
                    act.action, act.reason = "skipped", rds_skip_reason(db) or f"tagged {cfg.exclude_tag}"
                elif not dry_run:
                    try:
                        if operation == "stop":
                            rds.stop_db_instance(DBInstanceIdentifier=db_id)
                        else:
                            rds.start_db_instance(DBInstanceIdentifier=db_id)
                        act.action = done
                    except Exception as err:
                        act.action, act.reason = "error", str(err)
                actions.append(act)
    return actions
