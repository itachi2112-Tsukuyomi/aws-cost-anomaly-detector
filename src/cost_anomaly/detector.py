"""Z-score anomaly detection over daily cost series.

A day's cost for one series (usually one AWS service) is compared with the same
series over the preceding ``lookback`` days. It is an anomaly when all of these hold:

* the z-score ``(cost - mean) / stdev`` is at least ``z_threshold``;
* the absolute increase over the mean is at least ``min_increase`` (filters out
  statistically large but financially irrelevant moves, e.g. 0.01 -> 0.05);
* the day's cost is at least ``min_cost``.

Days missing from Cost Explorer output mean zero spend, so a service that appears
for the first time (flat zero history) is reported with an infinite z-score.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta


@dataclass(frozen=True)
class DetectorConfig:
    z_threshold: float = 3.0
    lookback_days: int = 30
    min_history_days: int = 7
    min_increase: float = 1.0
    min_cost: float = 1.0
    ignore: frozenset[str] = frozenset({"Tax"})


@dataclass
class Contributor:
    """A resource (or usage type / tag value) that drove an anomaly."""

    key: str
    kind: str  # "resource", "tag" or "usage type"
    cost: float
    baseline: float
    share: float  # fraction of the series' increase explained by this contributor
    details: dict[str, str] = field(default_factory=dict)

    @property
    def increase(self) -> float:
        return self.cost - self.baseline


@dataclass
class Anomaly:
    series: str
    day: date
    cost: float
    mean: float
    stdev: float
    z_score: float
    currency: str = "USD"
    contributors: list[Contributor] = field(default_factory=list)

    @property
    def increase(self) -> float:
        return self.cost - self.mean

    @property
    def increase_pct(self) -> float | None:
        return None if self.mean == 0 else self.increase / self.mean * 100

    @property
    def key(self) -> str:
        return f"{self.day.isoformat()}|{self.series}"

    def to_dict(self) -> dict:
        return {
            "series": self.series,
            "day": self.day.isoformat(),
            "cost": round(self.cost, 4),
            "mean": round(self.mean, 4),
            "stdev": round(self.stdev, 4),
            "z_score": None if math.isinf(self.z_score) else round(self.z_score, 2),
            "increase": round(self.increase, 4),
            "increase_pct": None if self.increase_pct is None else round(self.increase_pct, 1),
            "currency": self.currency,
            "contributors": [
                {
                    "key": c.key,
                    "kind": c.kind,
                    "cost": round(c.cost, 4),
                    "baseline": round(c.baseline, 4),
                    "share": round(c.share, 3),
                    "details": c.details,
                }
                for c in self.contributors
            ],
        }


def history_window(day: date, lookback_days: int) -> list[date]:
    """The ``lookback_days`` days before ``day`` (oldest first)."""
    return [day - timedelta(days=i) for i in range(lookback_days, 0, -1)]


def zscore(value: float, history: list[float]) -> tuple[float, float, float]:
    """Return (mean, sample stdev, z). z is +inf for an increase over a flat history."""
    mean = statistics.fmean(history)
    stdev = statistics.stdev(history) if len(history) > 1 else 0.0
    if stdev == 0:
        if value > mean:
            return mean, 0.0, math.inf
        return mean, 0.0, 0.0
    return mean, stdev, (value - mean) / stdev


def detect(
    series: dict[str, dict[date, float]],
    day: date,
    config: DetectorConfig = DetectorConfig(),
    currency: str = "USD",
    data_start: date | None = None,
) -> list[Anomaly]:
    """Find series whose cost on ``day`` is anomalous. Sorted by increase, largest first.

    ``data_start`` is the first day the cost data covers (e.g. a new account); days
    before it are not treated as zero spend.
    """
    window = [d for d in history_window(day, config.lookback_days) if data_start is None or d >= data_start]
    if len(window) < config.min_history_days:
        return []  # not enough history to judge any series
    anomalies = []
    for name, by_day in series.items():
        if name in config.ignore:
            continue
        history = [by_day.get(d, 0.0) for d in window]
        cost = by_day.get(day, 0.0)
        mean, stdev, z = zscore(cost, history)
        if z >= config.z_threshold and cost - mean >= config.min_increase and cost >= config.min_cost:
            anomalies.append(Anomaly(name, day, cost, mean, stdev, z, currency))
    anomalies.sort(key=lambda a: a.increase, reverse=True)
    return anomalies


def rank_contributors(
    series: dict[str, dict[date, float]],
    day: date,
    baseline_days: list[date],
    kind: str,
    top_n: int = 3,
) -> list[Contributor]:
    """Rank the members of a grouped series (e.g. resources of one service) by their increase on ``day``.

    The baseline of each member is its mean over ``baseline_days`` (missing days are zero).
    ``share`` is the member's increase divided by the sum of all positive increases.
    """
    rows = []
    for key, by_day in series.items():
        baseline = statistics.fmean([by_day.get(d, 0.0) for d in baseline_days]) if baseline_days else 0.0
        cost = by_day.get(day, 0.0)
        rows.append((key, cost, baseline, cost - baseline))
    total_up = sum(inc for *_, inc in rows if inc > 0)
    rows = [r for r in rows if r[3] > 0]
    rows.sort(key=lambda r: r[3], reverse=True)
    return [Contributor(key, kind, cost, baseline, (inc / total_up) if total_up else 0.0) for key, cost, baseline, inc in rows[:top_n]]
