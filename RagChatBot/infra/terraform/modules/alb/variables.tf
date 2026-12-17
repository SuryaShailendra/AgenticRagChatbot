variable "app_name" { type = string }
variable "environment" { type = string }
variable "vpc_id" { type = string }
variable "private_subnet_ids" { type = list(string) }
variable "security_group_id" { type = string }
variable "app_port" {
  type    = number
  default = 8000
}
variable "health_check_path" {
  type    = string
  default = "/api/health"
}
variable "idle_timeout" {
  description = "Seconds. Must exceed the slowest request: a RAG answer waits on a model call."
  type        = number
  default     = 120
}
variable "enable_deletion_protection" {
  type    = bool
  default = false
}
