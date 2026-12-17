variable "app_name" { type = string }
variable "environment" { type = string }
variable "account_id" { type = string }

variable "cluster_arn" { type = string }

variable "task_definition_arn" {
  description = "Unversioned family ARN, so each run uses the latest revision."
  type        = string
}

variable "container_name" {
  description = "Container whose command is overridden with the sync command."
  type        = string
}

variable "private_subnet_ids" { type = list(string) }
variable "security_group_id" { type = string }

variable "pass_role_arns" {
  description = "Exactly the task and execution roles the task definition names."
  type        = list(string)
}

variable "schedule_expression" {
  description = "When to sync. Default is 03:00 daily, off-peak for Bedrock."
  type        = string
  default     = "cron(0 3 * * ? *)"
}

variable "timezone" {
  type    = string
  default = "UTC"
}

variable "enabled" {
  description = "Set false to keep the schedule but stop it firing."
  type        = bool
  default     = true
}

variable "maximum_retry_attempts" {
  description = <<-EOT
    Retries of the RunTask call itself, not of the sync. The sync is safe to
    repeat -- it re-reads state from the index each run -- so a retry cannot
    corrupt anything, it can only cost embeddings.
  EOT
  type        = number
  default     = 2
}

variable "alarm_actions" {
  description = "SNS topics to notify when a run fails to start. Null creates the alarm with no action."
  type        = list(string)
  default     = null
}
