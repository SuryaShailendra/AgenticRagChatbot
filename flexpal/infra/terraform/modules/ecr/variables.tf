variable "app_name" { type = string }
variable "environment" { type = string }
variable "force_delete" {
  description = "Allow terraform destroy to remove a repository that still holds images."
  type        = bool
  default     = true
}
