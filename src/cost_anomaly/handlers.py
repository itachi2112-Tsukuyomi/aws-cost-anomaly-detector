"""AWS Lambda entry points (wired to EventBridge Scheduler by the Terraform in terraform/)."""

from __future__ import annotations

import logging

import boto3

from .attribution import AwsEnricher
from .config import Settings
from .service import run_detection, run_idle, slack_notifier
from .store import S3Store

logging.getLogger().setLevel(logging.INFO)


def detect(event, context):
    settings = Settings.from_env()
    ce = boto3.client("ce", region_name="us-east-1")  # Cost Explorer is a us-east-1 API
    store = S3Store(boto3.client("s3"), settings.bucket, settings.prefix)
    notify = slack_notifier(settings, boto3.client("secretsmanager"))
    enrich = AwsEnricher(boto3.client("ec2"), boto3.client("rds"))
    return run_detection(settings, ce, store, notify, enrich)


def stop_idle(event, context):
    settings = Settings.from_env()
    operation = (event or {}).get("operation", "stop-idle")
    if "dry_run" in (event or {}):
        settings.dry_run = bool(event["dry_run"])
    store = S3Store(boto3.client("s3"), settings.bucket, settings.prefix)
    notify = slack_notifier(settings, boto3.client("secretsmanager"))
    return run_idle(
        settings,
        boto3.client("ec2"),
        boto3.client("rds"),
        boto3.client("cloudwatch"),
        store,
        operation,
        notify,
    )
