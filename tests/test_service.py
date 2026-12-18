import json
from datetime import date, timedelta

import boto3
from moto import mock_aws

from cost_anomaly.config import Settings
from cost_anomaly.service import run_detection, run_idle, slack_notifier
from cost_anomaly.simulate import SyntheticCostExplorer, generate
from cost_anomaly.store import LocalStore, S3Store, anomalies_key, costs_key

TODAY = date(2026, 12, 1)
DAY = TODAY - timedelta(days=1)


def test_detection_alerts_once_per_anomaly(tmp_path):
    ce = SyntheticCostExplorer(generate(DAY), currency="INR")
    store = LocalStore(tmp_path)
    sent = []
    first = run_detection(Settings(), ce, store, sent.append, today=TODAY)
    assert first["anomalies"] == 2 and first["new_anomalies"] == 2 and first["currency"] == "INR"
    assert len(sent) == 1 and "gpu" not in json.dumps(sent[0])  # no enricher: raw resource ids
    assert "i-0f9e8d7c6b5a40099" in json.dumps(sent[0])

    second = run_detection(Settings(), ce, store, sent.append, today=TODAY)
    assert second["anomalies"] == 2 and second["new_anomalies"] == 0
    assert len(sent) == 1  # no duplicate Slack message

    saved = store.get_json(anomalies_key(DAY))
    assert len(saved["alerted"]) == 2
    snapshot = store.get_json(costs_key(DAY))
    assert snapshot["currency"] == "INR" and "Amazon SageMaker" in snapshot["series"]


def test_no_anomaly_no_message(tmp_path):
    ce = SyntheticCostExplorer(generate(DAY, spike=False))
    sent = []
    out = run_detection(Settings(), ce, LocalStore(tmp_path), sent.append, today=TODAY)
    assert out["anomalies"] == 0 and sent == []


@mock_aws
def test_s3_store_and_secret_webhook():
    s3 = boto3.client("s3", region_name="ap-south-1")
    s3.create_bucket(Bucket="costs", CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
    store = S3Store(s3, "costs", prefix="acct1")
    store.put_json("a/b.json", {"x": 1})
    assert store.get_json("a/b.json") == {"x": 1}
    assert store.get_json("missing.json", {}) == {}
    assert s3.list_objects_v2(Bucket="costs")["Contents"][0]["Key"] == "acct1/a/b.json"

    sm = boto3.client("secretsmanager", region_name="ap-south-1")
    arn = sm.create_secret(Name="slack", SecretString=json.dumps({"webhook_url": "https://hooks.slack.test/T/B/X"}))["ARN"]
    assert slack_notifier(Settings(slack_secret_arn=arn), sm) is not None
    assert slack_notifier(Settings(), sm) is None


@mock_aws
def test_run_idle_records_actions(tmp_path):
    ec2 = boto3.client("ec2", region_name="ap-south-1")
    image = ec2.describe_images()["Images"][0]["ImageId"]
    ec2.run_instances(
        ImageId=image,
        MinCount=1,
        MaxCount=1,
        TagSpecifications=[{"ResourceType": "instance", "Tags": [{"Key": "schedule", "Value": "office-hours"}]}],
    )
    store = LocalStore(tmp_path)
    sent = []
    out = run_idle(Settings(), ec2, None, None, store, "stop-scheduled", sent.append)
    assert out["dry_run"] is True and out["counts"] == {"would stop": 1}
    assert len(sent) == 1 and "dry run" in sent[0]["text"]
    files = list(tmp_path.rglob("*.json"))
    assert len(files) == 1 and "actions/dt=" in str(files[0])


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("Z_THRESHOLD", "2.5")
    monkeypatch.setenv("IGNORE_SERVICES", "Tax, Refund")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("ATTRIBUTION_GROUP_BY", "USAGE_TYPE")
    s = Settings.from_env()
    assert s.detector.z_threshold == 2.5
    assert s.detector.ignore == frozenset({"Tax", "Refund"})
    assert s.dry_run is False
    assert s.attribution.group_bys == ("USAGE_TYPE",)
