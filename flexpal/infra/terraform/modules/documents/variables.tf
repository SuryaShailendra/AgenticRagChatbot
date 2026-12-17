variable "app_name" { type = string }
variable "environment" { type = string }
variable "account_id" {
  description = "Suffixes the bucket name, which must be globally unique."
  type        = string
}

variable "force_destroy" {
  description = "Allow terraform destroy to remove the bucket with documents still in it."
  type        = bool
  default     = true
}
