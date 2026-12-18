from datetime import date

import boto3
from botocore.stub import Stubber

from cost_anomaly.costs import daily_cost_by_service, daily_cost_for_service


def group(key, amount, unit="INR"):
    return {"Keys": [key], "Metrics": {"UnblendedCost": {"Amount": str(amount), "Unit": unit}}}


def result(day, groups):
    return {"TimePeriod": {"Start": day, "End": day}, "Groups": groups, "Estimated": False}


def test_daily_cost_by_service_parses_and_paginates():
    ce = boto3.client("ce", region_name="us-east-1")
    stub = Stubber(ce)
    expected = {
        "TimePeriod": {"Start": "2026-11-01", "End": "2026-11-03"},
        "Granularity": "DAILY",
        "Metrics": ["UnblendedCost"],
        "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}],
    }
    stub.add_response(
        "get_cost_and_usage",
        {"ResultsByTime": [result("2026-11-01", [group("EC2", 10.5), group("S3", 0)])], "NextPageToken": "p2"},
        expected,
    )
    stub.add_response(
        "get_cost_and_usage",
        {"ResultsByTime": [result("2026-11-02", [group("EC2", 12.25)])]},
        expected | {"NextPageToken": "p2"},
    )
    with stub:
        series, currency = daily_cost_by_service(ce, date(2026, 11, 1), date(2026, 11, 2))
    assert currency == "INR"
    assert series == {"EC2": {date(2026, 11, 1): 10.5, date(2026, 11, 2): 12.25}}  # zero rows dropped
    stub.assert_no_pending_responses()


def test_tag_groups_are_renamed():
    ce = boto3.client("ce", region_name="us-east-1")
    stub = Stubber(ce)
    stub.add_response(
        "get_cost_and_usage",
        {"ResultsByTime": [result("2026-11-01", [group("Name$web-1", 3), group("Name$", 1)])]},
    )
    with stub:
        series = daily_cost_for_service(ce, "EC2", date(2026, 11, 1), date(2026, 11, 1), "TAG:Name")
    assert set(series) == {"web-1", "(untagged)"}
