variable "app_name" {
  description = "Application name, used as the prefix for every resource."
  type        = string
  default     = "flexpal"
}

variable "environment" {
  description = "Deployment environment (dev, staging, prod)."
  type        = string
  default     = "dev"
}

variable "aws_region" {
  description = "AWS region to deploy into."
  type        = string
  default     = "us-east-1"
}

variable "vpc_cidr" {
  description = "CIDR block for the VPC."
  type        = string
  default     = "10.40.0.0/16"
}

variable "az_count" {
  description = "Number of availability zones. The ALB requires at least two."
  type        = number
  default     = 2

  validation {
    condition     = var.az_count >= 2
    error_message = "An Application Load Balancer requires subnets in at least two availability zones."
  }
}

variable "single_nat_gateway" {
  description = <<-EOT
    Use one NAT gateway for all private subnets instead of one per AZ.
    One costs about half as much but is a single point of failure for egress.
    Set to false for production.
  EOT
  type        = bool
  default     = true
}

variable "image_tag" {
  description = "Container image tag to deploy. Overridden by CI per build."
  type        = string
  default     = "latest"
}

variable "task_cpu" {
  description = "Fargate task CPU units (1024 = 1 vCPU)."
  type        = number
  default     = 1024
}

variable "task_memory" {
  description = "Fargate task memory in MiB. Must be valid for task_cpu."
  type        = number
  default     = 2048
}

variable "desired_count" {
  description = "Baseline number of tasks."
  type        = number
  default     = 2
}

variable "min_capacity" {
  description = "Minimum tasks for autoscaling."
  type        = number
  default     = 2
}

variable "max_capacity" {
  description = "Maximum tasks for autoscaling."
  type        = number
  default     = 8
}

variable "bedrock_model_ids" {
  description = <<-EOT
    Bedrock inference profile IDs the task role may invoke. Kept narrow on
    purpose: a wildcard here is the difference between "can call Claude" and
    "can call anything Bedrock ever offers".
  EOT
  type        = list(string)
  default = [
    "us.anthropic.claude-sonnet-4-6",
    "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "amazon.titan-embed-text-v2:0",
  ]
}

variable "enable_opensearch" {
  description = <<-EOT
    Provision an OpenSearch Serverless collection for the vector store.

    COST WARNING: a collection bills a minimum of 2 OCUs for indexing and 2 for
    search, around USD 700 per month at on-demand rates, whether or not you
    query it. Left off so a `terraform apply` cannot quietly start that meter.
    With this false the service runs VECTOR_BACKEND=local, which is correct for
    the simulation but does not survive a task restart.
  EOT
  type        = bool
  default     = false
}

variable "log_retention_days" {
  description = "CloudWatch log retention."
  type        = number
  default     = 30
}

variable "api_throttle_rate_limit" {
  description = "API Gateway steady-state requests per second."
  type        = number
  default     = 50
}

variable "api_throttle_burst_limit" {
  description = "API Gateway burst capacity."
  type        = number
  default     = 100
}

variable "allowed_cors_origins" {
  description = "Origins permitted by the API Gateway CORS configuration."
  type        = list(string)
  default     = ["*"]
}

variable "enable_frontend" {
  description = <<-EOT
    Provision S3 + CloudFront for the React app, with /api/* proxied to the
    API Gateway on the same domain so the browser calls it same-origin.

    Cost is negligible when idle (per-request), unlike the ALB and NAT. The
    first apply takes a few minutes while the distribution deploys.
  EOT
  type        = bool
  default     = true
}

variable "enable_cache" {
  description = <<-EOT
    Provision ElastiCache for Redis as an exact-match response cache.

    A repeated question is then answered without an embedding call, a retrieval
    or a generation -- about USD 0.004 and 2.5 seconds saved per hit.

    COST WARNING: a node bills hourly whether or not it is read, and ElastiCache
    cannot be stopped, only deleted. cache.t4g.micro is roughly USD 12 a month,
    which at low traffic exceeds the model spend it saves. Worth it under real
    load; not in an idle dev environment.
  EOT
  type        = bool
  default     = false
}

variable "cache_node_type" {
  description = "ElastiCache node size. Capacity is not the constraint; the hourly rate is."
  type        = string
  default     = "cache.t4g.micro"
}

variable "cache_ttl_seconds" {
  description = <<-EOT
    How long a cached answer stays valid. The corpus is static here, so this
    could be long; an hour keeps a stale answer from outliving a re-ingest by
    much. Model and prompt changes invalidate entries by key, not by TTL.
  EOT
  type        = number
  default     = 3600
}

variable "enable_document_sync" {
  description = <<-EOT
    Schedule the daily S3 -> vector store sync as a one-off Fargate task.

    Costs nothing between runs: Fargate bills only while the task is up, and a
    sync of an unchanged corpus does no embedding at all. Requires a shared
    vector store to be useful -- with VECTOR_BACKEND=local the task writes to
    its own filesystem and exits, and the serving tasks never see the result.
  EOT
  type        = bool
  default     = true
}

variable "document_sync_schedule" {
  description = "EventBridge Scheduler expression. Default 03:00 UTC daily."
  type        = string
  default     = "cron(0 3 * * ? *)"
}

variable "documents_prefix" {
  description = "Key prefix within the documents bucket to sync. Empty means the whole bucket."
  type        = string
  default     = ""
}

variable "opensearch_standby_replicas" {
  description = <<-EOT
    DISABLED drops the OpenSearch Serverless floor from 2+2 OCUs to 0.5+0.5,
    roughly USD 175/month instead of USD 700, at the cost of AZ redundancy for
    the collection. ENABLED for production.
  EOT
  type        = string
  default     = "DISABLED"
}

# ── Evaluation ────────────────────────────────────────────────────────────────

variable "enable_eval" {
  description = <<-EOT
    Provision the RAGAS evaluation task and its results bucket. The task itself
    costs nothing idle — Fargate bills only while a run-task is executing — so
    this is safe to leave on. The cost is per run, in Bedrock judge tokens:
    roughly $1–3 for 100 questions.
  EOT
  type        = bool
  default     = true
}

variable "eval_task_cpu" {
  description = "Larger than the service's task: the eval holds the whole gold set and a pandas frame."
  type        = number
  default     = 1024
}

variable "eval_task_memory" {
  type    = number
  default = 2048
}

variable "eval_judge_model_id" {
  description = <<-EOT
    The judging model. Haiku by default: judging is classification against text
    that is already supplied — is this statement supported, is this chunk
    relevant — repeated 6–12 times per question. Sonnet multiplies the bill
    several-fold for a verdict on a question whose answer is already known.
  EOT
  type        = string
  default     = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
}

variable "eval_questions" {
  description = "Default gold set size when the task is run without --questions."
  type        = number
  default     = 100
}
