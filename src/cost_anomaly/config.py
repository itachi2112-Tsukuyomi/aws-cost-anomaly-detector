"""Settings read from environment variables (Lambda configuration or a local shell)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from .attribution import AttributionConfig
from .detector import DetectorConfig
from .idle import IdleConfig


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def _list(name: str, default: str) -> list[str]:
    return [p.strip() for p in os.environ.get(name, default).split(",") if p.strip()]


@dataclass
class Settings:
    bucket: str = ""
    prefix: str = ""
    slack_webhook_url: str = ""
    slack_secret_arn: str = ""
    account_label: str = ""
    metric: str = "UnblendedCost"
    target_offset_days: int = 1
    detector: DetectorConfig = field(default_factory=DetectorConfig)
    attribution: AttributionConfig = field(default_factory=AttributionConfig)
    idle: IdleConfig = field(default_factory=IdleConfig)
    dry_run: bool = True

    @classmethod
    def from_env(cls) -> Settings:
        e = os.environ.get
        metric = e("COST_METRIC", "UnblendedCost")
        return cls(
            bucket=e("COST_BUCKET", ""),
            prefix=e("COST_PREFIX", ""),
            slack_webhook_url=e("SLACK_WEBHOOK_URL", ""),
            slack_secret_arn=e("SLACK_SECRET_ARN", ""),
            account_label=e("ACCOUNT_LABEL", ""),
            metric=metric,
            target_offset_days=int(e("TARGET_OFFSET_DAYS", "1")),
            detector=DetectorConfig(
                z_threshold=float(e("Z_THRESHOLD", "3.0")),
                lookback_days=int(e("LOOKBACK_DAYS", "30")),
                min_history_days=int(e("MIN_HISTORY_DAYS", "7")),
                min_increase=float(e("MIN_INCREASE", "1.0")),
                min_cost=float(e("MIN_DAILY_COST", "1.0")),
                ignore=frozenset(_list("IGNORE_SERVICES", "Tax")),
            ),
            attribution=AttributionConfig(
                group_bys=tuple(_list("ATTRIBUTION_GROUP_BY", "RESOURCE_ID,TAG:Name,USAGE_TYPE")),
                top_n=int(e("TOP_CONTRIBUTORS", "3")),
                metric=metric,
            ),
            idle=IdleConfig(
                lookback_hours=int(e("IDLE_LOOKBACK_HOURS", "24")),
                cpu_threshold=float(e("IDLE_CPU_THRESHOLD", "5")),
                network_mb_per_hour=float(e("IDLE_NETWORK_MB_PER_HOUR", "5")),
                min_datapoints=int(e("IDLE_MIN_DATAPOINTS", "12")),
                require_opt_in=_bool("REQUIRE_OPT_IN", True),
                opt_in_tag=e("OPT_IN_TAG", "auto-stop"),
                exclude_tag=e("EXCLUDE_TAG", "do-not-stop"),
                schedule_tag=e("SCHEDULE_TAG", "schedule"),
                schedule_value=e("SCHEDULE_VALUE", "office-hours"),
            ),
            dry_run=_bool("DRY_RUN", True),
        )
