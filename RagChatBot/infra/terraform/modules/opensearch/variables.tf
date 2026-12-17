variable "app_name" { type = string }
variable "environment" { type = string }
variable "vpc_id" { type = string }
variable "private_subnet_ids" { type = list(string) }
variable "security_group_id" { type = string }
variable "access_principals" {
  description = "IAM role ARNs allowed to read and write the collection."
  type        = list(string)
}

variable "standby_replicas" {
  description = <<-EOT
    ENABLED keeps a standby replica and bills a 2+2 OCU minimum (~USD 700/mo).
    DISABLED drops to a 0.5+0.5 OCU minimum (~USD 175/mo) and gives up AZ
    redundancy for the collection.
  EOT
  type        = string
  default     = "DISABLED"

  validation {
    condition     = contains(["ENABLED", "DISABLED"], var.standby_replicas)
    error_message = "standby_replicas must be ENABLED or DISABLED."
  }
}
