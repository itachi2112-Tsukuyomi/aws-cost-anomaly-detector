"""Command-line entry point: run the jobs locally, simulate, or compare monthly spend.

python -m cost_anomaly simulate                 # no AWS needed: synthetic data
python -m cost_anomaly detect --dry-run         # real Cost Explorer, print instead of Slack
python -m cost_anomaly idle                     # list what the stopper would stop (dry run)
python -m cost_anomaly idle --execute           # actually stop idle, opted-in resources
python -m cost_anomaly savings --before 2026-10 --after 2026-11
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, timedelta

from . import slack
from .config import Settings
from .service import run_detection, run_idle, slack_notifier
from .store import LocalStore, S3Store


def _print_anomalies(summary: dict) -> None:
    print(f"Day {summary['day']}: {summary['services']} services, {summary['anomalies']} anomalies, {summary['new_anomalies']} new")
    for a in summary["alerted"]:
        z = "new spend" if a["z_score"] is None else f"z={a['z_score']}"
        print(f"  {a['series']}: {slack.money(a['cost'], a['currency'])} vs mean {slack.money(a['mean'], a['currency'])} ({z})")
        for c in a["contributors"]:
            extra = f" {c['details']}" if c["details"] else ""
            print(f"    - {c['kind']} {c['key']}{extra}: {slack.money(c['cost'], a['currency'])}, {c['share']:.0%} of the increase")


def _store(args, settings: Settings):
    if settings.bucket and not args.local:
        import boto3

        return S3Store(boto3.client("s3"), settings.bucket, settings.prefix)
    return LocalStore(args.out)


def cmd_simulate(args) -> int:
    from .simulate import SyntheticCostExplorer, generate

    settings = Settings.from_env()
    today = date.today()
    costs = generate(end=today - timedelta(days=1), days=args.days, seed=args.seed, scale=args.scale)
    ce = SyntheticCostExplorer(costs, currency=args.currency, resource_data=not args.no_resource_data)
    sent: list[dict] = []
    notify = slack_notifier(settings) if args.slack else sent.append
    summary = run_detection(settings, ce, LocalStore(args.out), notify, today=today)
    print("SYNTHETIC DATA - no AWS account was queried.\n")
    _print_anomalies(summary)
    if sent and args.show_payload:
        print("\nSlack payload:\n" + json.dumps(sent[0], indent=2, ensure_ascii=False))
    print(f"\nSnapshots written under {args.out}/ ; Cost Explorer calls: {ce.calls}")
    return 0


def cmd_detect(args) -> int:
    import boto3

    from .attribution import AwsEnricher

    settings = Settings.from_env()
    today = date.fromisoformat(args.date) + timedelta(days=settings.target_offset_days) if args.date else None
    ce = boto3.client("ce", region_name="us-east-1")
    printed: list[dict] = []
    notify = printed.append if args.dry_run else slack_notifier(settings, boto3.client("secretsmanager"))
    summary = run_detection(
        settings, ce, _store(args, settings), notify, AwsEnricher(boto3.client("ec2"), boto3.client("rds")), today=today
    )
    _print_anomalies(summary)
    if printed:
        print("\n(dry run) Slack message that would be sent:\n" + json.dumps(printed[0], indent=2, ensure_ascii=False))
    return 0


def cmd_idle(args) -> int:
    import boto3

    settings = Settings.from_env()
    settings.dry_run = not args.execute
    kw = {"region_name": args.region} if args.region else {}
    summary = run_idle(
        settings,
        boto3.client("ec2", **kw),
        boto3.client("rds", **kw),
        boto3.client("cloudwatch", **kw),
        _store(args, settings),
        args.operation,
        None,
    )
    print(f"{args.operation} ({'dry run' if settings.dry_run else 'EXECUTED'}): {summary['counts']}")
    for a in summary["actions"]:
        print(f"  {a['action']:<12} {a['kind']} {a['resource_id']} {a['name']} [{a['instance_type']}] - {a['reason']}")
    return 0


def _month(s: str) -> tuple[date, date]:
    start = date.fromisoformat(s + "-01")
    nxt = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return start, nxt


def cmd_savings(args) -> int:
    """Compare two calendar months of actual spend from Cost Explorer."""
    import boto3

    from .costs import monthly_cost

    ce = boto3.client("ce", region_name="us-east-1")
    before, currency = monthly_cost(ce, *_month(args.before))
    after, _ = monthly_cost(ce, *_month(args.after))
    services = [s.strip() for s in args.services.split(",")] if args.services else sorted(set(before) | set(after))
    print(f"{'Service':<50} {args.before:>14} {args.after:>14} {'change':>8}")
    tb = ta = 0.0
    for svc in services:
        b, a = before.get(svc, 0.0), after.get(svc, 0.0)
        tb, ta = tb + b, ta + a
        pct = "" if b == 0 else f"{(a - b) / b * 100:+.0f}%"
        print(f"{svc[:50]:<50} {slack.money(b, currency):>14} {slack.money(a, currency):>14} {pct:>8}")
    pct = "n/a" if tb == 0 else f"{(ta - tb) / tb * 100:+.1f}%"
    print(f"{'TOTAL':<50} {slack.money(tb, currency):>14} {slack.money(ta, currency):>14} {pct:>8}")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="cost_anomaly", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("simulate", help="run detection on synthetic data (no AWS)")
    s.add_argument("--days", type=int, default=45)
    s.add_argument("--seed", type=int, default=7)
    s.add_argument("--scale", type=float, default=1.0, help="multiply all synthetic costs")
    s.add_argument("--currency", default="USD")
    s.add_argument("--no-resource-data", action="store_true", help="mimic an account without resource-level data")
    s.add_argument("--slack", action="store_true", help="post to SLACK_WEBHOOK_URL")
    s.add_argument("--show-payload", action="store_true", help="print the Slack Block Kit payload")
    s.add_argument("--out", default="out")
    s.set_defaults(fn=cmd_simulate)

    d = sub.add_parser("detect", help="detect anomalies with real Cost Explorer data")
    d.add_argument("--date", help="day to analyse (YYYY-MM-DD); default: TARGET_OFFSET_DAYS before today")
    d.add_argument("--dry-run", action="store_true", help="print the Slack message instead of sending it")
    d.add_argument("--local", action="store_true", help="store snapshots locally even if COST_BUCKET is set")
    d.add_argument("--out", default="out")
    d.set_defaults(fn=cmd_detect)

    i = sub.add_parser("idle", help="find (and optionally stop) idle EC2/RDS instances")
    i.add_argument("--operation", default="stop-idle", choices=["stop-idle", "stop-scheduled", "start-scheduled"])
    i.add_argument("--execute", action="store_true", help="really stop/start (default is a dry run)")
    i.add_argument("--region")
    i.add_argument("--local", action="store_true")
    i.add_argument("--out", default="out")
    i.set_defaults(fn=cmd_idle)

    v = sub.add_parser("savings", help="compare two months of actual spend")
    v.add_argument("--before", required=True, help="YYYY-MM")
    v.add_argument("--after", required=True, help="YYYY-MM")
    v.add_argument("--services", help="comma-separated service names (default: all)")
    v.set_defaults(fn=cmd_savings)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
