data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  account   = data.aws_caller_identity.current.account_id
  partition = data.aws_partition.current.partition

  common_env = {
    COST_BUCKET      = aws_s3_bucket.costs.id
    SLACK_SECRET_ARN = aws_secretsmanager_secret.slack.arn
    ACCOUNT_LABEL    = var.account_label
  }
}

# ---------------------------------------------------------------- storage

resource "aws_s3_bucket" "costs" {
  bucket_prefix = "${var.name}-"
  force_destroy = false
}

resource "aws_s3_bucket_public_access_block" "costs" {
  bucket                  = aws_s3_bucket.costs.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "costs" {
  bucket = aws_s3_bucket.costs.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "costs" {
  bucket = aws_s3_bucket.costs.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "costs" {
  bucket = aws_s3_bucket.costs.id

  rule {
    id     = "expire-old-snapshots"
    status = "Enabled"
    filter {}
    expiration {
      days = 400
    }
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }
}

data "aws_iam_policy_document" "bucket_tls_only" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.costs.arn,
      "${aws_s3_bucket.costs.arn}/*",
    ]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "costs" {
  bucket = aws_s3_bucket.costs.id
  policy = data.aws_iam_policy_document.bucket_tls_only.json
}

# The webhook URL is set out of band so it never appears in Terraform state:
#   aws secretsmanager put-secret-value --secret-id <arn> --secret-string '{"webhook_url":"https://hooks.slack.com/services/..."}'
resource "aws_secretsmanager_secret" "slack" {
  name_prefix             = "${var.name}-slack-webhook-"
  description             = "Slack incoming webhook URL for cost anomaly alerts"
  recovery_window_in_days = 7
}

# ---------------------------------------------------------------- code

data "archive_file" "lambda" {
  type        = "zip"
  source_dir  = "${path.module}/../src"
  output_path = "${path.module}/.build/lambda.zip"
  excludes    = ["**/__pycache__/**", "**/*.pyc"]
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# ---------------------------------------------------------------- detector

resource "aws_iam_role" "detector" {
  name_prefix        = "${var.name}-detector-"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "detector" {
  statement {
    sid       = "CostExplorerRead"
    actions   = ["ce:GetCostAndUsage", "ce:GetCostAndUsageWithResources"]
    resources = ["*"]
  }
  statement {
    sid       = "DescribeForAttribution"
    actions   = ["ec2:DescribeInstances", "rds:DescribeDBInstances"]
    resources = ["*"]
  }
  statement {
    sid       = "Snapshots"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.costs.arn}/*"]
  }
  statement {
    sid       = "ListBucket"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.costs.arn]
  }
  statement {
    sid       = "SlackWebhook"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.slack.arn]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.detector.arn}:*"]
  }
}

resource "aws_iam_role_policy" "detector" {
  role   = aws_iam_role.detector.id
  policy = data.aws_iam_policy_document.detector.json
}

resource "aws_cloudwatch_log_group" "detector" {
  name              = "/aws/lambda/${var.name}-detector"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "detector" {
  function_name    = "${var.name}-detector"
  role             = aws_iam_role.detector.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "cost_anomaly.handlers.detect"
  filename         = data.archive_file.lambda.output_path
  source_code_hash = data.archive_file.lambda.output_base64sha256
  timeout          = 120
  memory_size      = 256

  environment {
    variables = merge(local.common_env, {
      Z_THRESHOLD          = tostring(var.z_threshold)
      LOOKBACK_DAYS        = tostring(var.lookback_days)
      MIN_INCREASE         = tostring(var.min_increase)
      MIN_DAILY_COST       = tostring(var.min_daily_cost)
      IGNORE_SERVICES      = var.ignore_services
      ATTRIBUTION_GROUP_BY = var.attribution_group_by
    })
  }

  depends_on = [aws_cloudwatch_log_group.detector]
}

# ---------------------------------------------------------------- idle stopper

resource "aws_iam_role" "stopper" {
  name_prefix        = "${var.name}-stopper-"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "stopper" {
  statement {
    sid       = "Discover"
    actions   = ["ec2:DescribeInstances", "rds:DescribeDBInstances", "cloudwatch:GetMetricData"]
    resources = ["*"]
  }

  # Idle stops: only resources carrying the opt-in tag (unless opt-in is disabled).
  statement {
    sid       = "StopIdleEc2"
    actions   = ["ec2:StopInstances"]
    resources = ["arn:${local.partition}:ec2:${var.region}:${local.account}:instance/*"]
    dynamic "condition" {
      for_each = var.require_opt_in ? [1] : []
      content {
        test     = "StringEquals"
        variable = "aws:ResourceTag/${var.opt_in_tag}"
        values   = ["true"]
      }
    }
  }
  statement {
    sid       = "StopIdleRds"
    actions   = ["rds:StopDBInstance"]
    resources = ["arn:${local.partition}:rds:${var.region}:${local.account}:db:*"]
    dynamic "condition" {
      for_each = var.require_opt_in ? [1] : []
      content {
        test     = "StringEquals"
        variable = "rds:db-tag/${var.opt_in_tag}"
        values   = ["true"]
      }
    }
  }

  # Office-hours stop/start: only resources tagged schedule=office-hours.
  statement {
    sid       = "OfficeHoursEc2"
    actions   = ["ec2:StopInstances", "ec2:StartInstances"]
    resources = ["arn:${local.partition}:ec2:${var.region}:${local.account}:instance/*"]
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/schedule"
      values   = ["office-hours"]
    }
  }
  statement {
    sid       = "OfficeHoursRds"
    actions   = ["rds:StopDBInstance", "rds:StartDBInstance"]
    resources = ["arn:${local.partition}:rds:${var.region}:${local.account}:db:*"]
    condition {
      test     = "StringEquals"
      variable = "rds:db-tag/schedule"
      values   = ["office-hours"]
    }
  }

  statement {
    sid       = "Audit"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.costs.arn}/*"]
  }
  statement {
    sid       = "SlackWebhook"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.slack.arn]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.stopper.arn}:*"]
  }
}

resource "aws_iam_role_policy" "stopper" {
  role   = aws_iam_role.stopper.id
  policy = data.aws_iam_policy_document.stopper.json
}

resource "aws_cloudwatch_log_group" "stopper" {
  name              = "/aws/lambda/${var.name}-idle-stopper"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "stopper" {
  function_name    = "${var.name}-idle-stopper"
  role             = aws_iam_role.stopper.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "cost_anomaly.handlers.stop_idle"
  filename         = data.archive_file.lambda.output_path
  source_code_hash = data.archive_file.lambda.output_base64sha256
  timeout          = 300
  memory_size      = 256

  environment {
    variables = merge(local.common_env, {
      DRY_RUN                  = tostring(var.dry_run)
      REQUIRE_OPT_IN           = tostring(var.require_opt_in)
      OPT_IN_TAG               = var.opt_in_tag
      EXCLUDE_TAG              = var.exclude_tag
      IDLE_LOOKBACK_HOURS      = tostring(var.idle_lookback_hours)
      IDLE_CPU_THRESHOLD       = tostring(var.idle_cpu_threshold)
      IDLE_NETWORK_MB_PER_HOUR = tostring(var.idle_network_mb_per_hour)
    })
  }

  depends_on = [aws_cloudwatch_log_group.stopper]
}

# ---------------------------------------------------------------- schedules (EventBridge Scheduler)

data "aws_iam_policy_document" "scheduler_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name_prefix        = "${var.name}-scheduler-"
  assume_role_policy = data.aws_iam_policy_document.scheduler_assume.json
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.detector.arn, aws_lambda_function.stopper.arn]
  }
}

resource "aws_iam_role_policy" "scheduler" {
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler.json
}

locals {
  schedules = merge(
    {
      detect = {
        expression = var.detection_schedule
        target     = aws_lambda_function.detector.arn
        input      = {}
      }
      stop-idle = {
        expression = var.idle_schedule
        target     = aws_lambda_function.stopper.arn
        input      = { operation = "stop-idle" }
      }
    },
    var.enable_office_hours ? {
      office-hours-stop = {
        expression = var.office_hours_stop
        target     = aws_lambda_function.stopper.arn
        input      = { operation = "stop-scheduled" }
      }
      office-hours-start = {
        expression = var.office_hours_start
        target     = aws_lambda_function.stopper.arn
        input      = { operation = "start-scheduled" }
      }
    } : {}
  )
}

resource "aws_scheduler_schedule" "this" {
  for_each = local.schedules

  name                         = "${var.name}-${each.key}"
  schedule_expression          = each.value.expression
  schedule_expression_timezone = var.timezone

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = each.value.target
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode(each.value.input)

    retry_policy {
      maximum_retry_attempts = 2
    }
  }
}

# ---------------------------------------------------------------- alarms

resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  for_each = {
    detector = aws_lambda_function.detector.function_name
    stopper  = aws_lambda_function.stopper.function_name
  }

  alarm_name          = "${each.value}-errors"
  alarm_description   = "The ${each.key} Lambda failed; cost alerts or stops may be missing."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = each.value }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
}
