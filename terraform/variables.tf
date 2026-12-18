variable "name" {
  description = "Prefix for every resource name."
  type        = string
  default     = "cost-anomaly"
}

variable "region" {
  description = "Region for the Lambdas, bucket and schedules (Cost Explorer itself is global)."
  type        = string
  default     = "ap-south-1"
}

variable "tags" {
  description = "Extra tags for every resource."
  type        = map(string)
  default     = {}
}

variable "account_label" {
  description = "Account name shown in Slack messages."
  type        = string
  default     = ""
}

variable "timezone" {
  description = "IANA time zone the schedules are written in."
  type        = string
  default     = "Asia/Kolkata"
}

# ---------------------------------------------------------------- detection

variable "detection_schedule" {
  description = "When to analyse yesterday's costs (EventBridge Scheduler expression, in var.timezone)."
  type        = string
  default     = "cron(0 9 * * ? *)"
}

variable "z_threshold" {
  description = "Minimum z-score for an anomaly."
  type        = number
  default     = 3
}

variable "lookback_days" {
  description = "Days of history the z-score baseline uses."
  type        = number
  default     = 30
}

variable "min_increase" {
  description = "Minimum increase over the baseline mean, in the account's billing currency."
  type        = number
  default     = 50
}

variable "min_daily_cost" {
  description = "Ignore services whose cost on the day is below this, in the billing currency."
  type        = number
  default     = 50
}

variable "ignore_services" {
  description = "Services never reported (comma-separated)."
  type        = string
  default     = "Tax"
}

variable "attribution_group_by" {
  description = "Groupings tried, in order, to name the responsible resource."
  type        = string
  default     = "RESOURCE_ID,TAG:Name,USAGE_TYPE"
}

# ---------------------------------------------------------------- idle stopper

variable "dry_run" {
  description = "When true the stopper only reports what it would stop. Set false once the dry-run reports look right."
  type        = bool
  default     = true
}

variable "idle_schedule" {
  description = "When to look for idle instances (in var.timezone)."
  type        = string
  default     = "cron(0 21 * * ? *)"
}

variable "require_opt_in" {
  description = "Only stop resources tagged <opt_in_tag>=true. If false, every resource not tagged <opt_in_tag>=false is a candidate."
  type        = bool
  default     = true
}

variable "opt_in_tag" {
  type    = string
  default = "auto-stop"
}

variable "exclude_tag" {
  type    = string
  default = "do-not-stop"
}

variable "idle_lookback_hours" {
  type    = number
  default = 24
}

variable "idle_cpu_threshold" {
  description = "An instance is idle if no hour's average CPU reached this percentage."
  type        = number
  default     = 5
}

variable "idle_network_mb_per_hour" {
  type    = number
  default = 5
}

variable "enable_office_hours" {
  description = "Also stop resources tagged schedule=office-hours in the evening and start them in the morning."
  type        = bool
  default     = true
}

variable "office_hours_stop" {
  type    = string
  default = "cron(0 20 ? * MON-FRI *)"
}

variable "office_hours_start" {
  type    = string
  default = "cron(0 9 ? * MON-FRI *)"
}

variable "log_retention_days" {
  type    = number
  default = 30
}
