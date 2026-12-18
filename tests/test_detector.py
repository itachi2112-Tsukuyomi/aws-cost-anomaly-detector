import math
from datetime import date, timedelta

import pytest

from cost_anomaly.detector import DetectorConfig, detect, history_window, rank_contributors, zscore

DAY = date(2026, 11, 30)


def flat_series(value, days=30, end=DAY):
    return {end - timedelta(days=i): value for i in range(1, days + 1)}


def wobbly(base, days=30, end=DAY):
    # deterministic +-5% pattern
    return {end - timedelta(days=i): base * (1 + 0.05 * ((i % 3) - 1)) for i in range(1, days + 1)}


def test_zscore_basic():
    mean, stdev, z = zscore(13, [9, 10, 11])
    assert mean == 10 and stdev == 1 and z == 3


def test_zscore_flat_history_increase_is_infinite():
    assert zscore(5, [0, 0, 0])[2] == math.inf
    assert zscore(0, [0, 0, 0])[2] == 0


def test_history_window_excludes_the_day_itself():
    w = history_window(DAY, 3)
    assert w == [DAY - timedelta(days=3), DAY - timedelta(days=2), DAY - timedelta(days=1)]


def test_detects_spike_and_ignores_steady_services():
    ec2 = wobbly(100) | {DAY: 400}
    s3 = wobbly(20) | {DAY: 20.5}
    found = detect({"EC2": ec2, "S3": s3}, DAY, DetectorConfig())
    assert [a.series for a in found] == ["EC2"]
    a = found[0]
    assert a.z_score > 3 and a.increase == pytest.approx(300, rel=0.01)
    assert a.increase_pct == pytest.approx(300, rel=0.02)


def test_small_absolute_increase_is_not_an_anomaly():
    # 10x in relative terms, but only 0.09 more money
    series = {"CloudWatch": wobbly(0.01) | {DAY: 0.1}}
    assert detect(series, DAY, DetectorConfig(min_increase=1.0)) == []
    assert len(detect(series, DAY, DetectorConfig(min_increase=0.05, min_cost=0.05))) == 1


def test_new_service_is_flagged_as_new_spend():
    found = detect({"SageMaker": {DAY: 50}, "EC2": wobbly(100) | {DAY: 100}}, DAY)
    assert [a.series for a in found] == ["SageMaker"]
    assert math.isinf(found[0].z_score) and found[0].increase_pct is None


def test_ignored_services_and_short_history():
    assert detect({"Tax": flat_series(1) | {DAY: 100}}, DAY) == []
    assert detect({"EC2": {DAY: 100}}, DAY, data_start=DAY - timedelta(days=3)) == []


def test_sorted_by_increase():
    series = {"A": wobbly(10) | {DAY: 60}, "B": wobbly(10) | {DAY: 500}}
    assert [a.series for a in detect(series, DAY)] == ["B", "A"]


def test_rank_contributors_shares():
    days = [DAY - timedelta(days=i) for i in range(1, 8)]
    series = {
        "i-big": {d: 1.0 for d in days} | {DAY: 31.0},  # +30
        "i-small": {d: 1.0 for d in days} | {DAY: 11.0},  # +10
        "i-down": {d: 5.0 for d in days} | {DAY: 0.0},  # decreased: not a contributor
    }
    ranked = rank_contributors(series, DAY, days, "resource")
    assert [c.key for c in ranked] == ["i-big", "i-small"]
    assert ranked[0].share == pytest.approx(0.75)
    assert ranked[0].increase == pytest.approx(30)


def test_anomaly_to_dict_is_json_friendly():
    import json

    a = detect({"SageMaker": {DAY: 50}}, DAY)[0]
    d = a.to_dict()
    json.dumps(d)
    assert d["z_score"] is None and d["day"] == DAY.isoformat()
