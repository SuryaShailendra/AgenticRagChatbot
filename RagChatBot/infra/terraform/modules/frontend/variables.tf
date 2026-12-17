variable "app_name" { type = string }
variable "environment" { type = string }
variable "account_id" {
  description = "Suffixes the bucket name, which must be globally unique."
  type        = string
}

variable "api_domain_name" {
  description = "API Gateway domain, host only — no scheme, no trailing slash."
  type        = string
}

variable "price_class" {
  description = "PriceClass_100 is North America and Europe only, and cheapest."
  type        = string
  default     = "PriceClass_100"
}
