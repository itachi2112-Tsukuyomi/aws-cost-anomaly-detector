import io
import json
from datetime import date

import pytest

from cost_anomaly import slack
from cost_anomaly.detector import Anomaly, Contributor
from cost_anomaly.idle import Action


def test_money():
    assert slack.money(1234.5, "INR") == "₹1,234.50"
    assert slack.money(-3, "USD") == "-$3.00"
    assert slack.money(2, "JPY") == "JPY 2.00"


def sample():
    a = Anomaly("Amazon EC2", date(2026, 11, 30), 2400, 120, 8, 285, "INR")
    a.contributors = [Contributor("i-0abc", "resource", 2300, 10, 0.99, {"name": "gpu-box", "owner": "ml-team"})]
    return a


def test_anomaly_message_names_the_resource():
    msg = slack.anomaly_message([sample()], account="test-account")
    text = json.dumps(msg, ensure_ascii=False)
    assert msg["blocks"][0]["type"] == "header"
    assert "i-0abc" in text and "gpu-box" in text and "ml-team" in text
    assert "+₹2,280.00" in text and "99% of the increase" in text


def test_actions_message_counts_only_acted_resources():
    acts = [Action("ec2", "i-1", "dev", "would stop", "idle"), Action("ec2", "i-2", "", "busy", "CPU")]
    msg = slack.actions_message(acts, dry_run=True)
    assert "1 resource(s) (dry run)" in msg["text"]
    assert "1 other resource(s)" in json.dumps(msg)


class FakeResponse(io.BytesIO):
    def __init__(self, status):
        super().__init__(b"ok")
        self.status = status


def test_post_sends_json_and_raises_on_error():
    seen = {}

    def opener(req, timeout):
        seen["body"] = json.loads(req.data)
        seen["type"] = req.get_header("Content-type")
        return FakeResponse(200)

    slack.post("https://hooks.slack.test/x", {"text": "hi"}, opener=opener)
    assert seen == {"body": {"text": "hi"}, "type": "application/json"}
    with pytest.raises(RuntimeError):
        slack.post("https://hooks.slack.test/x", {"text": "hi"}, opener=lambda req, timeout: FakeResponse(500))
