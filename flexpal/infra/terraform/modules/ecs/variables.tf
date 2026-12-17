variable "app_name" { type = string }
variable "environment" { type = string }
variable "private_subnet_ids" { type = list(string) }
variable "security_group_id" { type = string }
variable "target_group_arn" { type = string }
variable "alb_listener_arn" { type = string }
variable "alb_target_resource_label" {
  description = "app/<alb-name>/<alb-id>/targetgroup/<tg-name>/<tg-id>, for request-based scaling."
  type        = string
}
variable "ecr_repository_url" { type = string }
variable "image_tag" { type = string }
variable "task_cpu" { type = number }
variable "task_memory" { type = number }
variable "desired_count" { type = number }
variable "min_capacity" { type = number }
variable "max_capacity" { type = number }
variable "bedrock_model_ids" { type = list(string) }
variable "environment_variables" { type = map(string) }
variable "log_retention_days" { type = number }
variable "opensearch_collection_arn" {
  type    = string
  default = ""
}
variable "app_port" {
  type    = number
  default = 8000
}
variable "cpu_architecture" {
  description = "X86_64 or ARM64. ARM64 Fargate is cheaper; the image must match."
  type        = string
  default     = "X86_64"
}
variable "enable_execute_command" {
  type    = bool
  default = true
}
variable "requests_per_target" {
  type    = number
  default = 120
}

variable "jira_lambda_arn" {
  description = "Jira tool Lambda the task role may invoke. Empty grants nothing."
  type        = string
  default     = ""
}

variable "documents_bucket_arn" {
  description = "Document source bucket the task may read. Empty grants nothing."
  type        = string
  default     = ""
}

# A count must be known at plan time, and an ARN produced by another resource is
# not -- it is only known after apply. So whether these policies exist is driven
# by a plain boolean, while the ARN variables above supply the resource body.
variable "enable_opensearch_access" {
  description = "Grant the task role aoss:APIAccessAll on the collection."
  type        = bool
  default     = false
}

variable "enable_documents_access" {
  description = "Grant the task role read access to the documents bucket."
  type        = bool
  default     = false
}
