"""Lambda entry points wired end to end: moto for AWS, the synthetic Cost Explorer for billing data."""

import json
from datetime import date, timedelta

import boto3
from moto import mock_aws

from cost_anomaly import handlers
from cost_anomaly.simulate import SyntheticCostExplorer, generate


@mock_aws
def test_detect_handler(monkeypatch):
    s3 = boto3.client("s3", region_name="ap-south-1")
    s3.create_bucket(Bucket="costs", CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
    monkeypatch.setenv("COST_BUCKET", "costs")

    yesterday = date.today() - timedelta(days=1)
    fake_ce = SyntheticCostExplorer(generate(yesterday))
    real_client = boto3.client
    monkeypatch.setattr(handlers.boto3, "client", lambda name, **kw: fake_ce if name == "ce" else real_client(name, **kw))

    out = handlers.detect({}, None)
    assert out["new_anomalies"] == 2
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket="costs")["Contents"]]
    assert any(k.startswith("costs/dt=") for k in keys) and any(k.startswith("anomalies/dt=") for k in keys)


@mock_aws
def test_stop_idle_handler_defaults_to_dry_run(monkeypatch):
    s3 = boto3.client("s3", region_name="ap-south-1")
    s3.create_bucket(Bucket="costs", CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
    monkeypatch.setenv("COST_BUCKET", "costs")
    monkeypatch.delenv("DRY_RUN", raising=False)
    out = handlers.stop_idle({"operation": "stop-idle"}, None)
    assert out["dry_run"] is True
    json.dumps(out)
