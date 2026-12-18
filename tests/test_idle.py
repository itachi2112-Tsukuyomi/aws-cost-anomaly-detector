from datetime import UTC, datetime, timedelta

import boto3
import pytest
from moto import mock_aws

from cost_anomaly.idle import IdleConfig, rds_skip_reason, run_schedule, stop_idle, tag_eligible

NOW = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
CFG = IdleConfig()


def test_tag_eligibility():
    assert tag_eligible({"auto-stop": "true"}, CFG) == (True, "")
    assert tag_eligible({"auto-stop": "TRUE "}, CFG)[0]
    assert not tag_eligible({}, CFG)[0]
    assert not tag_eligible({"auto-stop": "true", "do-not-stop": ""}, CFG)[0]
    assert tag_eligible({}, IdleConfig(require_opt_in=False))[0]
    assert not tag_eligible({"auto-stop": "false"}, IdleConfig(require_opt_in=False))[0]


def test_rds_skip_reasons():
    assert rds_skip_reason({"ReadReplicaSourceDBInstanceIdentifier": "src"}) == "read replica"
    assert rds_skip_reason({"ReadReplicaDBInstanceIdentifiers": ["r1"]}) == "has read replicas"
    assert "Aurora" in rds_skip_reason({"DBClusterIdentifier": "c1"})
    assert rds_skip_reason({"Engine": "sqlserver-se", "MultiAZ": True}) == "SQL Server Multi-AZ"
    assert rds_skip_reason({"Engine": "postgres"}) == ""


def put_hourly(cw, namespace, metric, dim, value_id, values):
    for i, v in enumerate(values):
        cw.put_metric_data(
            Namespace=namespace,
            MetricData=[
                {
                    "MetricName": metric,
                    "Dimensions": [{"Name": dim, "Value": value_id}],
                    "Timestamp": NOW - timedelta(hours=i + 1),
                    "Value": v,
                }
            ],
        )


def launch(ec2, image, tags):
    spec = [{"ResourceType": "instance", "Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}] if tags else []
    return ec2.run_instances(ImageId=image, MinCount=1, MaxCount=1, InstanceType="t3.medium", TagSpecifications=spec)["Instances"][0][
        "InstanceId"
    ]


@pytest.fixture
def aws():
    with mock_aws():
        ec2 = boto3.client("ec2", region_name="ap-south-1")
        rds = boto3.client("rds", region_name="ap-south-1")
        cw = boto3.client("cloudwatch", region_name="ap-south-1")
        image = ec2.describe_images()["Images"][0]["ImageId"]
        yield ec2, rds, cw, image


def state(ec2, iid):
    return ec2.describe_instances(InstanceIds=[iid])["Reservations"][0]["Instances"][0]["State"]["Name"]


def test_stop_idle_ec2(aws):
    ec2, _, cw, image = aws
    idle = launch(ec2, image, {"Name": "dev-box", "auto-stop": "true"})
    busy = launch(ec2, image, {"auto-stop": "true"})
    not_opted = launch(ec2, image, {})
    protected = launch(ec2, image, {"auto-stop": "true", "do-not-stop": "yes"})
    young = launch(ec2, image, {"auto-stop": "true"})

    put_hourly(cw, "AWS/EC2", "CPUUtilization", "InstanceId", idle, [1.0] * 24)
    put_hourly(cw, "AWS/EC2", "NetworkIn", "InstanceId", idle, [100_000] * 24)
    put_hourly(cw, "AWS/EC2", "CPUUtilization", "InstanceId", busy, [2.0] * 20 + [60.0] * 4)
    put_hourly(cw, "AWS/EC2", "CPUUtilization", "InstanceId", young, [0.5] * 3)

    dry = {a.resource_id: a for a in stop_idle(ec2, None, cw, CFG, dry_run=True, now=NOW)}
    assert dry[idle].action == "would stop" and dry[idle].name == "dev-box"
    assert dry[idle].metrics["max_hourly_cpu"] == 1.0
    assert dry[busy].action == "busy" and "CPU peaked" in dry[busy].reason
    assert dry[not_opted].action == "skipped" and "not tagged" in dry[not_opted].reason
    assert dry[protected].action == "skipped" and "do-not-stop" in dry[protected].reason
    assert dry[young].action == "busy" and "datapoints" in dry[young].reason
    assert state(ec2, idle) == "running"  # dry run changed nothing

    acted = {a.resource_id: a for a in stop_idle(ec2, None, cw, CFG, dry_run=False, now=NOW)}
    assert acted[idle].action == "stopped"
    assert state(ec2, idle) in ("stopping", "stopped")
    assert state(ec2, busy) == "running" and state(ec2, not_opted) == "running"


def test_ec2_skip_rules():
    from cost_anomaly.idle import ec2_skip_reason

    base = {"RootDeviceType": "ebs", "Tags": []}
    assert ec2_skip_reason(base) == ""
    assert "Auto Scaling" in ec2_skip_reason(base | {"Tags": [{"Key": "aws:autoscaling:groupName", "Value": "x"}]})
    assert "Kubernetes" in ec2_skip_reason(base | {"Tags": [{"Key": "kubernetes.io/cluster/prod", "Value": "owned"}]})
    assert "Spot" in ec2_skip_reason(base | {"InstanceLifecycle": "spot"})
    assert "instance-store" in ec2_skip_reason({"RootDeviceType": "instance-store"})


def create_db(rds, name, tags):
    rds.create_db_instance(
        DBInstanceIdentifier=name,
        DBInstanceClass="db.t3.micro",
        Engine="postgres",
        MasterUsername="app",
        MasterUserPassword="not-a-real-password",
        AllocatedStorage=20,
        Tags=[{"Key": k, "Value": v} for k, v in tags.items()],
    )


def test_stop_idle_rds(aws):
    _, rds, cw, _ = aws
    create_db(rds, "test-db", {"auto-stop": "true"})
    create_db(rds, "busy-db", {"auto-stop": "true"})
    put_hourly(cw, "AWS/RDS", "DatabaseConnections", "DBInstanceIdentifier", "test-db", [0] * 24)
    put_hourly(cw, "AWS/RDS", "CPUUtilization", "DBInstanceIdentifier", "test-db", [1.5] * 24)
    put_hourly(cw, "AWS/RDS", "DatabaseConnections", "DBInstanceIdentifier", "busy-db", [0] * 23 + [3])

    acted = {a.resource_id: a for a in stop_idle(None, rds, cw, CFG, dry_run=False, now=NOW)}
    assert acted["test-db"].action == "stopped"
    assert acted["busy-db"].action == "busy" and "connection" in acted["busy-db"].reason
    status = {d["DBInstanceIdentifier"]: d["DBInstanceStatus"] for d in rds.describe_db_instances()["DBInstances"]}
    assert status["test-db"] in ("stopping", "stopped") and status["busy-db"] == "available"


def test_office_hours_schedule(aws):
    ec2, rds, _, image = aws
    office = launch(ec2, image, {"schedule": "office-hours"})
    always_on = launch(ec2, image, {})
    create_db(rds, "office-db", {"schedule": "office-hours"})

    dry = run_schedule(ec2, rds, CFG, "stop", dry_run=True)
    assert {(a.resource_id, a.action) for a in dry} == {(office, "would stop"), ("office-db", "would stop")}

    run_schedule(ec2, rds, CFG, "stop", dry_run=False)
    assert state(ec2, office) == "stopped" and state(ec2, always_on) == "running"
    started = run_schedule(ec2, rds, CFG, "start", dry_run=False)
    assert {a.resource_id for a in started if a.action == "started"} == {office, "office-db"}
    with pytest.raises(ValueError):
        run_schedule(ec2, rds, CFG, "reboot")
