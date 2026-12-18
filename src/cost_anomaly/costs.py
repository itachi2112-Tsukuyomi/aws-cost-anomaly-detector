"""Cost Explorer queries.

Cost Explorer's API is served from us-east-1 whatever region the caller runs in, and
each request costs USD 0.01, so a detection run makes one paginated call for the
service series plus one call per anomalous service for attribution.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from botocore.exceptions import ClientError

log = logging.getLogger(__name__)

# Cost Explorer keeps resource-level daily data for the last 14 days only.
RESOURCE_DATA_DAYS = 14


def _parse_results(pages: list[dict[str, Any]], metric: str) -> tuple[dict[str, dict[date, float]], str]:
    series: dict[str, dict[date, float]] = {}
    currency = "USD"
    for page in pages:
        for result in page.get("ResultsByTime", []):
            day = date.fromisoformat(result["TimePeriod"]["Start"])
            for group in result.get("Groups", []):
                key = "/".join(group["Keys"])
                m = group["Metrics"][metric]
                currency = m.get("Unit") or currency
                amount = float(m["Amount"])
                if amount != 0:
                    by_day = series.setdefault(key, {})
                    by_day[day] = by_day.get(day, 0.0) + amount
    return series, currency


def _paginate(call, **kwargs) -> list[dict[str, Any]]:
    pages = []
    token = None
    while True:
        if token:
            kwargs["NextPageToken"] = token
        page = call(**kwargs)
        pages.append(page)
        token = page.get("NextPageToken")
        if not token:
            return pages


def daily_cost_by_service(ce, start: date, end: date, metric: str = "UnblendedCost") -> tuple[dict[str, dict[date, float]], str]:
    """Daily cost per AWS service for ``start`` <= day <= ``end``.

    Returns ({service: {day: amount}}, currency). The currency is whatever the account
    bills in (USD for AWS Inc., INR for AWS India / AISPL accounts).
    """
    pages = _paginate(
        ce.get_cost_and_usage,
        TimePeriod={"Start": start.isoformat(), "End": (end + timedelta(days=1)).isoformat()},
        Granularity="DAILY",
        Metrics=[metric],
        GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}],
    )
    return _parse_results(pages, metric)


def daily_cost_for_service(
    ce, service: str, start: date, end: date, group_by: str, metric: str = "UnblendedCost"
) -> dict[str, dict[date, float]]:
    """Daily cost of one service grouped by RESOURCE_ID, USAGE_TYPE or TAG:<key>."""
    time_period = {"Start": start.isoformat(), "End": (end + timedelta(days=1)).isoformat()}
    service_filter = {"Dimensions": {"Key": "SERVICE", "Values": [service]}}
    if group_by == "RESOURCE_ID":
        pages = _paginate(
            ce.get_cost_and_usage_with_resources,
            TimePeriod=time_period,
            Granularity="DAILY",
            Metrics=[metric],
            Filter=service_filter,
            GroupBy=[{"Type": "DIMENSION", "Key": "RESOURCE_ID"}],
        )
    elif group_by.startswith("TAG:"):
        pages = _paginate(
            ce.get_cost_and_usage,
            TimePeriod=time_period,
            Granularity="DAILY",
            Metrics=[metric],
            Filter=service_filter,
            GroupBy=[{"Type": "TAG", "Key": group_by[4:]}],
        )
    else:
        pages = _paginate(
            ce.get_cost_and_usage,
            TimePeriod=time_period,
            Granularity="DAILY",
            Metrics=[metric],
            Filter=service_filter,
            GroupBy=[{"Type": "DIMENSION", "Key": group_by}],
        )
    series, _ = _parse_results(pages, metric)
    if group_by.startswith("TAG:"):
        # Tag groups come back as "Name$web-1"; "Name$" means untagged.
        series = {(k.split("$", 1)[1] or "(untagged)"): v for k, v in series.items()}
    return series


def monthly_cost(ce, month_start: date, month_end_exclusive: date, metric: str = "UnblendedCost") -> tuple[dict[str, float], str]:
    """Total cost per service for a calendar month (used by the savings report)."""
    pages = _paginate(
        ce.get_cost_and_usage,
        TimePeriod={"Start": month_start.isoformat(), "End": month_end_exclusive.isoformat()},
        Granularity="MONTHLY",
        Metrics=[metric],
        GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}],
    )
    series, currency = _parse_results(pages, metric)
    return {svc: sum(days.values()) for svc, days in series.items()}, currency


def is_unavailable(err: ClientError) -> bool:
    """True when a grouping is not available (resource-level data not enabled, tag not activated...)."""
    code = err.response.get("Error", {}).get("Code", "")
    return code in {"DataUnavailableException", "ValidationException", "AccessDeniedException", "BillExpirationException"}
