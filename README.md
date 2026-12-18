# AWS Cost Anomaly Detector

A serverless FinOps tool: every morning it pulls yesterday's AWS bill from Cost Explorer, flags services whose
spend jumped (z-score against their own 30-day history), works out which resource caused the jump and posts a
Slack alert that names it. A second job stops idle EC2 and RDS instances on a schedule.

**Tech stack:** Python, AWS (Lambda, EventBridge, Cost Explorer, S3), Slack API, Terraform

- Daily z-score detection per AWS service, with guards against noise (minimum absolute increase, minimum
  daily cost, ignored services such as Tax) and "new spend" detection for services that appear for the first time.
- Root-cause attribution: the anomalous service's cost is split by resource ID (Cost Explorer resource-level
  data), then by `Name` tag, then by usage type, and the top contributors are named in Slack with their share of
  the increase and their Name/Owner tags.
- Idle stopper: stops opted-in EC2 and RDS instances whose CloudWatch metrics show no real use, plus optional
  office-hours stop/start; dry run by default, with least-privilege IAM conditioned on resource tags.
- Every run is stored in S3 (cost snapshots, anomalies, stop actions) in Hive-style partitions, and alerts are
  de-duplicated so a re-run never pages twice.

## Architecture

```text
 EventBridge Scheduler (Asia/Kolkata)
   ├── 09:00 daily ───────────► Lambda: detector ──► Cost Explorer (GetCostAndUsage, ...WithResources)
   │                              │   z-score per service, attribution, enrichment (EC2/RDS tags)
   │                              ├──► S3  costs/dt=YYYY-MM-DD/, anomalies/dt=YYYY-MM-DD/
   │                              └──► Slack incoming webhook (URL in Secrets Manager)
   ├── 21:00 daily ───────────► Lambda: idle-stopper (operation=stop-idle)
   │                              │   EC2/RDS inventory + CloudWatch GetMetricData
   │                              ├──► ec2:StopInstances / rds:StopDBInstance (tag-conditioned IAM)
   │                              ├──► S3  actions/dt=YYYY-MM-DD/
   │                              └──► Slack summary
   └── 20:00 / 09:00 Mon-Fri ─► Lambda: idle-stopper (stop-scheduled / start-scheduled)
                                  resources tagged schedule=office-hours
```

## How detection works

For each service, the cost on the target day `x` is compared with the previous `LOOKBACK_DAYS` (30) days.
Days with no Cost Explorer row count as zero spend.

```text
z = (x - mean) / stdev        anomaly if  z >= Z_THRESHOLD (3)
                                     and  x - mean >= MIN_INCREASE
                                     and  x >= MIN_DAILY_COST
```

A flat history (stdev 0) with an increase is reported as **new spend** (for example the first day of a SageMaker
notebook). The absolute thresholds stop tiny services from alerting on statistically large but irrelevant moves.
Thresholds are in the account's billing currency: USD for AWS Inc. accounts, INR for AWS India (AISPL) accounts.

**Attribution.** For each anomaly the detector re-queries that one service for the last 14 days, grouped by:

1. `RESOURCE_ID`: needs *resource-level data at daily granularity* enabled in Cost Explorer settings (a paid
   opt-in);
2. `TAG:Name`: needs `Name` activated as a cost allocation tag;
3. `USAGE_TYPE`: always available.

Each member's increase is its cost on the day minus its own 13-day average; the first grouping whose named
members explain at least half of the increase wins. EC2 instance IDs and RDS ARNs are then described to add their
`Name`, `Owner` and instance type to the alert.

## Idle resource stopper

| Rule | Default |
|---|---|
| Opt-in | only resources tagged `auto-stop=true` (`REQUIRE_OPT_IN=false` targets everything not tagged `auto-stop=false`) |
| Never touched | tag `do-not-stop`; Auto Scaling group members; EKS/Kubernetes nodes; Spot and instance-store instances; RDS read replicas, primaries with replicas, Aurora members, SQL Server Multi-AZ |
| Idle EC2 | at least 12 hourly datapoints in the last 24 h, no hour with average CPU >= 5 %, network < 5 MB/h |
| Idle RDS | at least 12 hourly datapoints, zero `DatabaseConnections` in every hour, CPU < 5 % |
| Office hours | resources tagged `schedule=office-hours` are stopped at 20:00 and started at 09:00, Monday–Friday |
| Dry run | `DRY_RUN=true` until you set `dry_run = false` in Terraform |

IAM enforces the same tag rules: the stopper can only call `ec2:StopInstances` on instances tagged
`auto-stop=true`, and start/stop only instances tagged `schedule=office-hours`. RDS restarts a stopped instance
after 7 days; the nightly run stops it again if it is still idle.

## Quick start

Try the whole pipeline on synthetic data (no AWS account needed):

```bash
pip install -r requirements-dev.txt
make simulate
```

```text
SYNTHETIC DATA - no AWS account was queried.

Day 2026-12-17: 6 services, 2 anomalies, 2 new
  Amazon Elastic Compute Cloud - Compute: ₹2,436.98 vs mean ₹115.53 (z=251.93)
    - resource i-0f9e8d7c6b5a40099: ₹2,323.20, 100% of the increase
  Amazon SageMaker: ₹520.00 vs mean ₹0.00 (new spend)
    - resource arn:aws:sagemaker:ap-south-1:123456789012:notebook-instance/exp: ₹520.00, 100% of the increase
```

Against a real account (read-only; prints the Slack message instead of sending it):

```bash
export AWS_PROFILE=...            # needs ce:GetCostAndUsage*, ec2/rds Describe*
PYTHONPATH=src python -m cost_anomaly detect --dry-run --local
PYTHONPATH=src python -m cost_anomaly idle             # what would be stopped (dry run)
```

## Deploy

```bash
cd terraform
cp terraform.tfvars.example terraform.tfvars    # set thresholds; keep dry_run = true at first
terraform init && terraform apply
# store the Slack incoming webhook URL (kept out of Terraform state):
aws secretsmanager put-secret-value --secret-id "$(terraform output -raw slack_secret_arn)" \
  --secret-string '{"webhook_url":"https://hooks.slack.com/services/..."}'
aws lambda invoke --function-name "$(terraform output -raw detector_function)" /dev/stdout
```

Then tag the test instances you want managed (`auto-stop=true` or `schedule=office-hours`), read a few dry-run
summaries in Slack or under `actions/` in the bucket, and set `dry_run = false`.

Running cost: Cost Explorer charges USD 0.01 per API request; a normal day is one request plus one or two per
anomalous service. Lambda, Scheduler and S3 usage stay within a few cents a month.

## Measuring savings

Savings are measured from the bill, not estimated: compare two full months of actual spend.

```bash
PYTHONPATH=src python -m cost_anomaly savings --before 2026-10 --after 2026-11 \
  --services "Amazon Elastic Compute Cloud - Compute,Amazon Relational Database Service"
```

## Configuration

Set by Terraform as Lambda environment variables; the same names work for local CLI runs.

| Variable | Default | Meaning |
|---|---|---|
| `Z_THRESHOLD` | 3.0 | minimum z-score |
| `LOOKBACK_DAYS` | 30 | baseline window |
| `MIN_INCREASE` / `MIN_DAILY_COST` | 1.0 (Terraform: 50) | absolute guards, billing currency |
| `IGNORE_SERVICES` | `Tax` | never alert on these |
| `ATTRIBUTION_GROUP_BY` | `RESOURCE_ID,TAG:Name,USAGE_TYPE` | attribution order |
| `TARGET_OFFSET_DAYS` | 1 | analyse the day this many days ago |
| `DRY_RUN` | true | stopper reports only |
| `REQUIRE_OPT_IN`, `OPT_IN_TAG`, `EXCLUDE_TAG` | true, `auto-stop`, `do-not-stop` | stopper eligibility |
| `IDLE_LOOKBACK_HOURS`, `IDLE_CPU_THRESHOLD`, `IDLE_NETWORK_MB_PER_HOUR` | 24, 5, 5 | idle definition |
| `COST_BUCKET`, `SLACK_SECRET_ARN` / `SLACK_WEBHOOK_URL` | | storage and alerting |

## Development

```bash
make test        # pytest; AWS is mocked with moto, Cost Explorer with botocore Stubber and a synthetic CE
make lint        # ruff
make tf-validate
```

```text
src/cost_anomaly/
  detector.py      z-score detection and contributor ranking (pure functions)
  costs.py         Cost Explorer queries and pagination
  attribution.py   resource / tag / usage-type attribution and EC2/RDS enrichment
  idle.py          idle detection and stop/start rules
  slack.py         Block Kit messages and webhook client
  store.py         S3 (or local) persistence
  service.py       the two jobs with injected clients
  handlers.py      Lambda entry points
  cli.py           simulate / detect / idle / savings
  simulate.py      synthetic Cost Explorer for demos and tests
terraform/         S3, Secrets Manager, IAM, Lambda, EventBridge Scheduler, CloudWatch alarms
```
