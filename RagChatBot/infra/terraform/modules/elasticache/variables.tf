variable "app_name" { type = string }
variable "environment" { type = string }
variable "vpc_id" { type = string }
variable "private_subnet_ids" { type = list(string) }

variable "tasks_security_group_id" {
  description = "Fargate tasks' security group — the only permitted client."
  type        = string
}

variable "node_type" {
  description = <<-EOT
    cache.t4g.micro is the cheapest current-generation node, around USD 12 a
    month, with 0.5 GiB. The cached payload is a JSON ChatResponse of a few KiB,
    so capacity is not the constraint here; the hourly rate is.
  EOT
  type        = string
  default     = "cache.t4g.micro"
}

variable "engine_version" {
  type    = string
  default = "7.1"
}

variable "parameter_group_name" {
  description = "Must match the engine's major version."
  type        = string
  default     = "default.redis7"
}

variable "port" {
  type    = number
  default = 6379
}
