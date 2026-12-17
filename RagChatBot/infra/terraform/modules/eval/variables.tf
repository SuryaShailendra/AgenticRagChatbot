variable "name_prefix" { type = string }
variable "account_id"  { type = string }
variable "aws_region"  { type = string }

variable "cluster_arn"            { type = string }
variable "task_execution_role_arn" { type = string }
variable "task_role_arn"          { type = string }
variable "container_name"         { type = string }
variable "image"                  { type = string }
variable "log_group_name"         { type = string }

variable "task_cpu" {
  type    = number
  default = 1024
}
variable "task_memory" {
  type    = number
  default = 2048
}

variable "environment_variables" {
  description = "Env vars for the eval task, mirroring the service's."
  type        = map(string)
  default     = {}
}

variable "tags" {
  type    = map(string)
  default = {}
}
