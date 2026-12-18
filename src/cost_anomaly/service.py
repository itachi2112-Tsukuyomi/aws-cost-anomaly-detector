"""The two jobs, with their AWS clients injected so they can be tested and run locally."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

from . import slack
from .attribution import attribute
from .config import Settings
from .costs import daily_cost_by_service
from .detector import detect
from .idle import run_schedule, stop_idle
from .store import Store, actions_key, anomalies_key, costs_key, serialise_series

log = logging.getLogger(__name__)

Notifier = Callable[[dict], None]


def run_detection(
    settings: Settings,
    ce,
    store: Store,
    notify: Notifier | None = None,
    enrich: Callable[[str], dict[str, str]] | None = None,
    today: date | None = None,
) -> dict:
    """Fetch daily costs, detect anomalies for the target day, attribute and alert on new ones."""
    today = today or datetime.now(UTC).date()
    day = today - timedelta(days=settings.target_offset_days)
    start = day - timedelta(days=settings.detector.lookback_days)

    series, currency = daily_cost_by_service(ce, start, day, settings.metric)
    store.put_json(costs_key(day), {"currency": currency, "metric": settings.metric, "series": serialise_series(series)})

    anomalies = detect(series, day, settings.detector, currency)
    previous = store.get_json(anomalies_key(day), {}) or {}
    alerted = set(previous.get("alerted", []))
    new = [a for a in anomalies if a.key not in alerted]

    for a in new:
        a.contributors = attribute(ce, a, settings.attribution, enrich)

    if new and notify:
        notify(slack.anomaly_message(new, settings.account_label))
        alerted |= {a.key for a in new}

    store.put_json(
        anomalies_key(day),
        {
            "day": day.isoformat(),
            "currency": currency,
            "alerted": sorted(alerted),
            "anomalies": [a.to_dict() for a in (new or anomalies)],
        },
    )
    summary = {
        "day": day.isoformat(),
        "currency": currency,
        "services": len(series),
        "anomalies": len(anomalies),
        "new_anomalies": len(new),
        "alerted": [a.to_dict() for a in new],
    }
    log.info("detection summary: %s", json.dumps({k: v for k, v in summary.items() if k != "alerted"}))
    return summary


def run_idle(
    settings: Settings,
    ec2,
    rds,
    cw,
    store: Store,
    operation: str = "stop-idle",
    notify: Notifier | None = None,
    now: datetime | None = None,
) -> dict:
    """operation: stop-idle (metric based), stop-scheduled or start-scheduled (office-hours tag)."""
    now = now or datetime.now(UTC)
    if operation == "stop-idle":
        actions = stop_idle(ec2, rds, cw, settings.idle, settings.dry_run, now)
    elif operation in ("stop-scheduled", "start-scheduled"):
        actions = run_schedule(ec2, rds, settings.idle, operation.split("-")[0], settings.dry_run)
    else:
        raise ValueError(f"unknown operation {operation!r}")

    run_id = f"{operation}-{now.strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}"
    record = {"operation": operation, "dry_run": settings.dry_run, "at": now.isoformat(), "actions": [a.to_dict() for a in actions]}
    store.put_json(actions_key(now.date(), run_id), record)

    acted = [a for a in actions if a.action not in ("skipped", "busy")]
    if acted and notify:
        notify(slack.actions_message(actions, settings.dry_run))
    counts: dict[str, int] = {}
    for a in actions:
        counts[a.action] = counts.get(a.action, 0) + 1
    return {"operation": operation, "dry_run": settings.dry_run, "counts": counts, "actions": record["actions"]}


def slack_notifier(settings: Settings, secretsmanager=None) -> Notifier | None:
    """Resolve the webhook URL (env var, or a Secrets Manager secret holding the URL or {"webhook_url": ...})."""
    url = settings.slack_webhook_url
    if not url and settings.slack_secret_arn and secretsmanager is not None:
        raw = secretsmanager.get_secret_value(SecretId=settings.slack_secret_arn)["SecretString"].strip()
        url = json.loads(raw).get("webhook_url", "") if raw.startswith("{") else raw
    if not url:
        log.warning("no Slack webhook configured; alerts are only logged and stored")
        return None
    return lambda payload: slack.post(url, payload)
