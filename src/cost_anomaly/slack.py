"""Slack notifications via an incoming webhook (Block Kit messages)."""

from __future__ import annotations

import json
import math
import urllib.request
from collections.abc import Callable, Sequence

from .detector import Anomaly
from .idle import Action

SYMBOLS = {"USD": "$", "INR": "₹", "EUR": "EUR ", "GBP": "GBP "}
CE_CONSOLE = "https://us-east-1.console.aws.amazon.com/cost-management/home#/cost-explorer"


def money(amount: float, currency: str) -> str:
    sign = "-" if amount < 0 else ""
    return f"{sign}{SYMBOLS.get(currency, currency + ' ')}{abs(amount):,.2f}"


def _contributor_line(a: Anomaly) -> str:
    if not a.contributors:
        return "_Could not attribute the increase to a resource (enable resource-level data in Cost Explorer)._"
    lines = []
    for c in a.contributors:
        label = f"`{c.key}`"
        extra = ", ".join(f"{k}: {v}" for k, v in c.details.items())
        if extra:
            label += f" ({extra})"
        lines.append(
            f"• {c.kind} {label}: {money(c.cost, a.currency)} vs {money(c.baseline, a.currency)}/day avg — {c.share:.0%} of the increase"
        )
    return "\n".join(lines)


def anomaly_message(anomalies: Sequence[Anomaly], account: str = "") -> dict:
    """Build one Slack message covering every anomaly of a run."""
    total = sum(a.increase for a in anomalies)
    currency = anomalies[0].currency if anomalies else "USD"
    title = f"AWS cost anomaly: {len(anomalies)} service(s), +{money(total, currency)} above normal"
    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": f"Day: *{anomalies[0].day.isoformat()}*" + (f"  |  Account: `{account}`" if account else "")}
            ],
        },
    ]
    for a in anomalies:
        z = "new spend" if math.isinf(a.z_score) else f"z = {a.z_score:.1f}"
        pct = "" if a.increase_pct is None else f" ({a.increase_pct:+.0f}%)"
        blocks.append({"type": "divider"})
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"*{a.series}*: {money(a.cost, a.currency)} vs {money(a.mean, a.currency)}/day "
                        f"(± {money(a.stdev, a.currency)}) — *+{money(a.increase, a.currency)}*{pct}, {z}\n" + _contributor_line(a)
                    ),
                },
            }
        )
    blocks.append(
        {
            "type": "actions",
            "elements": [{"type": "button", "text": {"type": "plain_text", "text": "Open Cost Explorer"}, "url": CE_CONSOLE}],
        }
    )
    return {"text": title, "blocks": blocks}


def actions_message(actions: Sequence[Action], dry_run: bool) -> dict:
    """Summarise what the idle stopper stopped (or would stop)."""
    done = [a for a in actions if a.action in ("stopped", "started", "would stop", "would start")]
    verb = "would act on" if dry_run else "acted on"
    title = f"Idle resource stopper {verb} {len(done)} resource(s)" + (" (dry run)" if dry_run else "")
    lines = [f"• *{a.action}* {a.kind} `{a.resource_id}`" + (f" ({a.name})" if a.name else "") + f" — {a.reason}" for a in done]
    skipped = len(actions) - len(done)
    if skipped:
        lines.append(f"_{skipped} other resource(s) checked and left running._")
    return {
        "text": title,
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
            {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines) or "Nothing to do."}},
        ],
    }


def post(webhook_url: str, payload: dict, opener: Callable = urllib.request.urlopen, timeout: float = 10) -> None:
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        if status >= 300:
            raise RuntimeError(f"Slack webhook returned HTTP {status}")
