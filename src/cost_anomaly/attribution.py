"""Name the resource behind an anomaly.

For an anomalous service the detector asks Cost Explorer for the same service's
daily cost split by, in order:

1. ``RESOURCE_ID`` (needs "resource-level data at daily granularity" enabled in
   Cost Explorer settings; covers the last 14 days),
2. a cost allocation tag such as ``TAG:Name`` (the tag must be activated in Billing),
3. ``USAGE_TYPE`` (always available).

The first grouping that explains the increase wins. Resource IDs are then enriched
with their Name/Owner tags where the resource can be described.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from botocore.exceptions import ClientError

from .costs import RESOURCE_DATA_DAYS, daily_cost_for_service, is_unavailable
from .detector import Anomaly, Contributor, rank_contributors

log = logging.getLogger(__name__)

UNATTRIBUTED = {"NoResourceId", "(untagged)", ""}
KIND = {"RESOURCE_ID": "resource", "USAGE_TYPE": "usage type"}


@dataclass(frozen=True)
class AttributionConfig:
    group_bys: tuple[str, ...] = ("RESOURCE_ID", "TAG:Name", "USAGE_TYPE")
    top_n: int = 3
    metric: str = "UnblendedCost"
    min_explained: float = 0.5  # stop at the first grouping whose named members explain >= 50% of the increase
    min_share: float = 0.05  # do not list contributors that explain less than 5% of the increase


def attribute(
    ce,
    anomaly: Anomaly,
    config: AttributionConfig = AttributionConfig(),
    enrich: Callable[[str], dict[str, str]] | None = None,
) -> list[Contributor]:
    """Return the top contributors to ``anomaly`` (possibly empty)."""
    start = anomaly.day - timedelta(days=RESOURCE_DATA_DAYS - 1)
    baseline_days = [start + timedelta(days=i) for i in range((anomaly.day - start).days)]
    best: list[Contributor] = []
    for group_by in config.group_bys:
        try:
            series = daily_cost_for_service(ce, anomaly.series, start, anomaly.day, group_by, config.metric)
        except ClientError as err:
            if is_unavailable(err):
                log.info("grouping %s unavailable for %s: %s", group_by, anomaly.series, err)
                continue
            raise
        kind = KIND.get(group_by, "tag " + group_by[4:] if group_by.startswith("TAG:") else group_by.lower())
        ranked = rank_contributors(series, anomaly.day, baseline_days, kind, top_n=config.top_n + 1)
        named = [c for c in ranked if c.key not in UNATTRIBUTED and c.share >= config.min_share][: config.top_n]
        explained = sum(c.share for c in named)
        if named and explained >= config.min_explained:
            best = named
            break
        if named and not best:
            best = named  # keep the best partial answer in case nothing explains more
    if enrich:
        for c in best:
            if c.kind == "resource":
                try:
                    c.details.update(enrich(c.key))
                except Exception as err:  # enrichment is best-effort
                    log.info("could not describe %s: %s", c.key, err)
    return best


class AwsEnricher:
    """Looks up Name/Owner tags and instance types for EC2 instances and RDS databases."""

    TAG_KEYS = ("Name", "Owner", "owner", "Team", "team", "Environment", "env")

    def __init__(self, ec2=None, rds=None):
        self.ec2, self.rds = ec2, rds

    def __call__(self, resource_id: str) -> dict[str, str]:
        rid = resource_id.rsplit("/", 1)[-1]
        if self.ec2 is not None and rid.startswith("i-"):
            res = self.ec2.describe_instances(InstanceIds=[rid])
            inst = res["Reservations"][0]["Instances"][0]
            tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
            return self._pick(tags) | {"type": inst["InstanceType"], "state": inst["State"]["Name"]}
        if self.rds is not None and ":db:" in resource_id:
            db_id = resource_id.split(":db:", 1)[1]
            db = self.rds.describe_db_instances(DBInstanceIdentifier=db_id)["DBInstances"][0]
            tags = {t["Key"]: t["Value"] for t in db.get("TagList", [])}
            return self._pick(tags) | {"type": db["DBInstanceClass"], "state": db["DBInstanceStatus"]}
        return {}

    def _pick(self, tags: dict[str, str]) -> dict[str, str]:
        return {k.lower(): tags[k] for k in self.TAG_KEYS if k in tags}
