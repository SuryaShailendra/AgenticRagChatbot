# FlexPal — ECS Fargate behind an internal ALB, fronted by an HTTP API Gateway.
#
#   Internet → API Gateway (throttle, CORS, access logs)
#            → VPC link
#            → internal ALB (health checks, target draining)
#            → ECS Fargate tasks in private subnets
#            → Bedrock (models + embeddings) via NAT
#
# Nothing here is applied by default. Review `terraform plan` before apply:
# the NAT gateway and, if enabled, the OpenSearch collection both bill hourly.

locals {
  prefix   = "${var.app_name}-${var.environment}"
  app_port = 8000

  # The service reads these at startup. Model routing itself lives in
  # app/llm/model_config.yaml inside the image, not here.
  app_environment = merge(
    {
      APP_NAME                = var.app_name
      APP_ENV                 = var.environment
      AWS_REGION              = var.aws_region
      BEDROCK_TIMEOUT_SECONDS = "25"
      EMBEDDING_BACKEND       = "bedrock"
      EMBEDDING_MODEL_ID      = "amazon.titan-embed-text-v2:0"
      EMBEDDING_DIM           = "1024"
      CLOUDWATCH_METRICS      = "true"
      FRONTEND_ORIGINS        = join(",", var.allowed_cors_origins)
      JIRA_LAMBDA_NAME        = module.jira_tool.function_name
      CACHE_TTL_SECONDS       = tostring(var.cache_ttl_seconds)
      DOCUMENTS_BUCKET        = module.documents.bucket_name
      DOCUMENTS_PREFIX        = var.documents_prefix
      EVAL_JUDGE_MODEL_ID     = var.eval_judge_model_id
      EVAL_QUESTIONS          = tostring(var.eval_questions)
    },
    var.enable_cache ? {
      CACHE_BACKEND = "redis"
      REDIS_HOST    = module.cache[0].endpoint
      REDIS_PORT    = tostring(module.cache[0].port)
      } : {
      CACHE_BACKEND = "none"
    },
    var.enable_opensearch ? {
      VECTOR_BACKEND   = "opensearch"
      OPENSEARCH_HOST  = replace(module.opensearch[0].collection_endpoint, "https://", "")
      OPENSEARCH_PORT  = "443"
      OPENSEARCH_INDEX = "flexpal-docs"
      } : {
      VECTOR_BACKEND = "local"
    },
  )
}

module "network" {
  source = "./modules/network"

  app_name           = var.app_name
  environment        = var.environment
  vpc_cidr           = var.vpc_cidr
  az_count           = var.az_count
  single_nat_gateway = var.single_nat_gateway
  app_port           = local.app_port
}

module "ecr" {
  source = "./modules/ecr"

  app_name    = var.app_name
  environment = var.environment
}

module "alb" {
  source = "./modules/alb"

  app_name           = var.app_name
  environment        = var.environment
  vpc_id             = module.network.vpc_id
  private_subnet_ids = module.network.private_subnet_ids
  security_group_id  = module.network.alb_security_group_id
  app_port           = local.app_port
  health_check_path  = "/api/health"
}

module "opensearch" {
  source = "./modules/opensearch"
  count  = var.enable_opensearch ? 1 : 0

  app_name           = var.app_name
  environment        = var.environment
  vpc_id             = module.network.vpc_id
  private_subnet_ids = module.network.private_subnet_ids
  security_group_id  = module.network.tasks_security_group_id
  # The data access policy must name the task role, which the ECS module
  # creates — so the role ARN is predicted here to avoid a dependency cycle.
  access_principals = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${local.prefix}-task"]
  standby_replicas  = var.opensearch_standby_replicas
}

module "documents" {
  source = "./modules/documents"

  app_name    = var.app_name
  environment = var.environment
  account_id  = data.aws_caller_identity.current.account_id
}

module "scheduler" {
  source = "./modules/scheduler"
  count  = var.enable_document_sync ? 1 : 0

  app_name    = var.app_name
  environment = var.environment
  account_id  = data.aws_caller_identity.current.account_id

  cluster_arn         = module.ecs.cluster_arn
  task_definition_arn = module.ecs.task_definition_family_arn
  container_name      = module.ecs.container_name
  private_subnet_ids  = module.network.private_subnet_ids
  security_group_id   = module.network.tasks_security_group_id

  # Exactly the two roles the task definition names, nothing wider.
  pass_role_arns = [module.ecs.task_role_arn, module.ecs.execution_role_arn]

  schedule_expression = var.document_sync_schedule
}

module "cache" {
  source = "./modules/elasticache"
  count  = var.enable_cache ? 1 : 0

  app_name                = var.app_name
  environment             = var.environment
  vpc_id                  = module.network.vpc_id
  private_subnet_ids      = module.network.private_subnet_ids
  tasks_security_group_id = module.network.tasks_security_group_id
  node_type               = var.cache_node_type
}

module "jira_tool" {
  source = "./modules/lambda"

  app_name           = var.app_name
  environment        = var.environment
  source_dir         = "${path.root}/../../lambda/jira_tool"
  log_retention_days = var.log_retention_days
}

module "frontend" {
  source = "./modules/frontend"
  count  = var.enable_frontend ? 1 : 0

  app_name    = var.app_name
  environment = var.environment
  account_id  = data.aws_caller_identity.current.account_id
  # Host only: the API Gateway endpoint is a URL, and CloudFront wants a domain.
  api_domain_name = replace(replace(module.apigateway.api_endpoint, "https://", ""), "/", "")
}

module "ecs" {
  source = "./modules/ecs"

  app_name           = var.app_name
  environment        = var.environment
  private_subnet_ids = module.network.private_subnet_ids
  security_group_id  = module.network.tasks_security_group_id
  target_group_arn   = module.alb.target_group_arn
  alb_listener_arn   = module.alb.listener_arn
  # ALBRequestCountPerTarget needs this exact composite label:
  #   app/<alb-name>/<alb-id>/targetgroup/<tg-name>/<tg-id>
  # The ALB ARN yields the first three segments; the target group ARN carries
  # "targetgroup" in its service portion, which the slice drops, so the literal
  # has to be put back or PutScalingPolicy rejects the label.
  alb_target_resource_label = "${join("/", slice(split("/", module.alb.arn), 1, 4))}/targetgroup/${join("/", slice(split("/", module.alb.target_group_arn), 1, 3))}"

  ecr_repository_url = module.ecr.repository_url
  image_tag          = var.image_tag
  app_port           = local.app_port

  task_cpu      = var.task_cpu
  task_memory   = var.task_memory
  desired_count = var.desired_count
  min_capacity  = var.min_capacity
  max_capacity  = var.max_capacity

  bedrock_model_ids         = var.bedrock_model_ids
  environment_variables     = local.app_environment
  log_retention_days        = var.log_retention_days
  opensearch_collection_arn = var.enable_opensearch ? module.opensearch[0].collection_arn : ""
  enable_opensearch_access  = var.enable_opensearch
  documents_bucket_arn      = module.documents.bucket_arn
  enable_documents_access   = true
  # Predicted rather than referenced: a count cannot depend on a value that is
  # unknown until apply, and the real ARN is only known once the function
  # exists. The name is deterministic, so the two always agree.
  jira_lambda_arn = "arn:aws:lambda:${var.aws_region}:${data.aws_caller_identity.current.account_id}:function:${local.prefix}-jira-tool"

  # The target group must be attached to a listener before the service
  # registers against it, or ECS fails the first deployment.
  depends_on = [module.alb]
}

module "apigateway" {
  source = "./modules/apigateway"

  app_name             = var.app_name
  environment          = var.environment
  private_subnet_ids   = module.network.private_subnet_ids
  security_group_id    = module.network.vpc_link_security_group_id
  alb_listener_arn     = module.alb.listener_arn
  throttle_rate_limit  = var.api_throttle_rate_limit
  throttle_burst_limit = var.api_throttle_burst_limit
  log_retention_days   = var.log_retention_days
  allowed_cors_origins = var.allowed_cors_origins
}

data "aws_caller_identity" "current" {}

# ── Evaluation ────────────────────────────────────────────────────────────────
# A one-off task, started on demand with `aws ecs run-task`. Not scheduled by
# default: a RAGAS run costs real judge tokens, so it belongs to a prompt or
# retrieval change rather than to the calendar.
module "eval" {
  count  = var.enable_eval ? 1 : 0
  source = "./modules/eval"

  name_prefix = local.prefix
  account_id  = data.aws_caller_identity.current.account_id
  aws_region  = var.aws_region

  cluster_arn             = module.ecs.cluster_arn
  task_execution_role_arn = module.ecs.execution_role_arn
  task_role_arn           = module.ecs.task_role_arn
  container_name          = module.ecs.container_name
  # Its own tag: the eval image is the serving image plus the RAGAS toolchain.
  image          = "${module.ecr.repository_url}:eval"
  log_group_name = module.ecs.log_group_name

  task_cpu    = var.eval_task_cpu
  task_memory = var.eval_task_memory

  environment_variables = local.app_environment

  tags = { Component = "eval" }
}
