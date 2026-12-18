output "bucket" {
  description = "S3 bucket with cost snapshots, anomalies and stop actions."
  value       = aws_s3_bucket.costs.id
}

output "detector_function" {
  value = aws_lambda_function.detector.function_name
}

output "stopper_function" {
  value = aws_lambda_function.stopper.function_name
}

output "slack_secret_arn" {
  value = aws_secretsmanager_secret.slack.arn
}

output "set_slack_webhook" {
  description = "Run this once with your webhook URL."
  value       = "aws secretsmanager put-secret-value --secret-id ${aws_secretsmanager_secret.slack.arn} --secret-string '{\"webhook_url\":\"https://hooks.slack.com/services/...\"}'"
}
