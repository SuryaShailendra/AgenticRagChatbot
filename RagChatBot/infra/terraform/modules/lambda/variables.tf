variable "app_name" { type = string }
variable "environment" { type = string }

variable "source_dir" {
  description = "Directory holding handler.py, zipped at plan time."
  type        = string
}

variable "timeout_seconds" {
  description = "Lambda timeout. The caller's read timeout should exceed this."
  type        = number
  default     = 20
}

variable "memory_mb" {
  description = <<-EOT
    Memory, which also sets the CPU share. The handler scans up to 2,975
    generated records per search, so this is CPU-bound rather than memory-bound.
  EOT
  type        = number
  default     = 512
}

variable "log_retention_days" {
  type    = number
  default = 30
}
