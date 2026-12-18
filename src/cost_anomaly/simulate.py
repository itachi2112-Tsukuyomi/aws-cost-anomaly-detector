"""A synthetic Cost Explorer for demos and tests.

``SyntheticCostExplorer`` answers ``get_cost_and_usage`` and
``get_cost_and_usage_with_resources`` in Cost Explorer's response format from
generated per-resource daily costs, so the whole pipeline (detection, attribution,
Slack formatting) can run without an AWS account. Every number it produces is
made up; it is not a model of any real account.
"""

from __future__ import annotations

import random
from collections import defaultdict
from datetime import date, timedelta

EC2 = "Amazon Elastic Compute Cloud - Compute"
RDS = "Amazon Relational Database Service"
S3 = "Amazon Simple Storage Service"
CW = "AmazonCloudWatch"
NAT = "EC2 - Other"
SAGEMAKER = "Amazon SageMaker"


# Name tags of the synthetic resources (what a TAG:Name grouping returns).
NAME_TAGS = {
    "i-0a1b2c3d4e5f60001": "api-server",
    "i-0a1b2c3d4e5f60002": "worker",
    "i-0f9e8d7c6b5a40099": "gpu-experiment",
}


class SyntheticCostExplorer:
    def __init__(
        self,
        costs: dict[tuple[str, str, str], dict[date, float]],
        currency: str = "USD",
        name_tags: dict[str, str] | None = None,
        resource_data: bool = True,
    ):
        # costs[(service, resource_id, usage_type)][day] = amount
        self.costs = costs
        self.currency = currency
        self.name_tags = NAME_TAGS if name_tags is None else name_tags
        self.resource_data = resource_data  # False mimics an account without resource-level data enabled
        self.calls: list[str] = []

    # -- helpers
    def _days(self, period: dict) -> list[date]:
        start, end = date.fromisoformat(period["Start"]), date.fromisoformat(period["End"])
        return [start + timedelta(days=i) for i in range((end - start).days)]

    def _response(self, period: dict, key_fn, metric: str, service_filter: str | None) -> dict:
        results = []
        for day in self._days(period):
            grouped: dict[str, float] = defaultdict(float)
            for (service, resource, usage), by_day in self.costs.items():
                if service_filter and service != service_filter:
                    continue
                amount = by_day.get(day, 0.0)
                if amount:
                    grouped[key_fn(service, resource, usage)] += amount
            results.append(
                {
                    "TimePeriod": {"Start": day.isoformat(), "End": (day + timedelta(days=1)).isoformat()},
                    "Groups": [
                        {"Keys": [k], "Metrics": {metric: {"Amount": f"{v:.10f}", "Unit": self.currency}}}
                        for k, v in sorted(grouped.items())
                    ],
                    "Estimated": False,
                }
            )
        return {"ResultsByTime": results, "GroupDefinitions": []}

    @staticmethod
    def _service_filter(kwargs) -> str | None:
        f = kwargs.get("Filter")
        return f["Dimensions"]["Values"][0] if f else None

    # -- Cost Explorer API surface used by the detector
    def get_cost_and_usage(self, **kwargs) -> dict:
        self.calls.append("get_cost_and_usage")
        group = kwargs["GroupBy"][0]
        metric = kwargs["Metrics"][0]
        if group["Type"] == "TAG":
            key_fn = lambda s, r, u: f"{group['Key']}$" + self.name_tags.get(r, "")  # noqa: E731
        elif group["Key"] == "SERVICE":
            key_fn = lambda s, r, u: s  # noqa: E731
        elif group["Key"] == "USAGE_TYPE":
            key_fn = lambda s, r, u: u  # noqa: E731
        else:
            raise ValueError(f"unsupported grouping {group}")
        return self._response(kwargs["TimePeriod"], key_fn, metric, self._service_filter(kwargs))

    def get_cost_and_usage_with_resources(self, **kwargs) -> dict:
        self.calls.append("get_cost_and_usage_with_resources")
        if not self.resource_data:
            from botocore.exceptions import ClientError

            raise ClientError(
                {"Error": {"Code": "DataUnavailableException", "Message": "Resource-level data is not enabled"}},
                "GetCostAndUsageWithResources",
            )
        return self._response(kwargs["TimePeriod"], lambda s, r, u: r or "NoResourceId", kwargs["Metrics"][0], self._service_filter(kwargs))


def generate(
    end: date,
    days: int = 45,
    seed: int = 7,
    scale: float = 1.0,
    spike: bool = True,
) -> dict[tuple[str, str, str], dict[date, float]]:
    """Daily costs for a small test account, with a weekday pattern and noise.

    With ``spike=True`` the last day has two injected incidents: a forgotten GPU
    instance and a SageMaker notebook that appears for the first time.
    """
    rng = random.Random(seed)
    costs: dict[tuple[str, str, str], dict[date, float]] = defaultdict(dict)
    start = end - timedelta(days=days - 1)
    steady = [
        (EC2, "i-0a1b2c3d4e5f60001", "APS3-BoxUsage:t3.medium", 1.00),
        (EC2, "i-0a1b2c3d4e5f60002", "APS3-BoxUsage:t3.small", 0.50),
        (RDS, "arn:aws:rds:ap-south-1:123456789012:db:app-db", "APS3-InstanceUsage:db.t3.micro", 0.41),
        (S3, "app-assets-bucket", "APS3-TimedStorage-ByteHrs", 0.12),
        (CW, "", "APS3-CW:MetricMonitorUsage", 0.08),
        (NAT, "", "APS3-NatGateway-Hours", 1.08),
    ]
    for i in range(days):
        day = start + timedelta(days=i)
        weekday_factor = 0.85 if day.weekday() >= 5 else 1.0
        for service, resource, usage, base in steady:
            noise = rng.gauss(1.0, 0.04)
            costs[(service, resource, usage)][day] = round(base * weekday_factor * noise * scale, 4)
    if spike:
        costs[(EC2, "i-0f9e8d7c6b5a40099", "APS3-BoxUsage:g5.xlarge")][end] = round(24 * 1.21 * scale, 4)
        costs[(SAGEMAKER, "arn:aws:sagemaker:ap-south-1:123456789012:notebook-instance/exp", "APS3-Notebk:ml.t3.xlarge")][end] = round(
            6.5 * scale, 4
        )
    return dict(costs)
