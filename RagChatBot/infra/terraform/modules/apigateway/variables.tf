variable "app_name" { type = string }
variable "environment" { type = string }
variable "private_subnet_ids" { type = list(string) }
variable "security_group_id" { type = string }
variable "alb_listener_arn" { type = string }
variable "throttle_rate_limit" { type = number }
variable "throttle_burst_limit" { type = number }
variable "log_retention_days" { type = number }
variable "allowed_cors_origins" { type = list(string) }
variable "integration_timeout_ms" {
  description = "API Gateway hard-caps this at 29000 ms."
  type        = number
  default     = 29000

  validation {
    condition     = var.integration_timeout_ms > 50 && var.integration_timeout_ms <= 29000
    error_message = "HTTP API integration timeout must be between 50 and 29000 milliseconds."
  }
}
