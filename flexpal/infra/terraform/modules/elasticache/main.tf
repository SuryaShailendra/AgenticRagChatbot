# ElastiCache for Redis — exact-match response cache.
#
# One node, no replica: the cache holds nothing that cannot be recomputed, so a
# failover would buy availability for data whose loss costs one model call. A
# replica doubles the bill to protect a cache.
#
# COST: billed hourly whether or not it is read, and ElastiCache has no stop --
# pausing it means deleting it. cache.t4g.micro is about USD 12/month.

locals {
  prefix = "${var.app_name}-${var.environment}"
}

resource "aws_elasticache_subnet_group" "main" {
  name       = "${local.prefix}-cache"
  subnet_ids = var.private_subnet_ids
  tags       = { Name = "${local.prefix}-cache" }
}

# Its own group rather than reusing the tasks' group: membership is the rule
# here, so the cache is reachable from the tasks and from nothing else.
resource "aws_security_group" "cache" {
  name        = "${local.prefix}-cache"
  description = "ElastiCache: ingress from the Fargate tasks only"
  vpc_id      = var.vpc_id

  tags = { Name = "${local.prefix}-cache" }
}

resource "aws_vpc_security_group_ingress_rule" "from_tasks" {
  security_group_id            = aws_security_group.cache.id
  description                  = "Redis from the Fargate tasks"
  referenced_security_group_id = var.tasks_security_group_id
  from_port                    = var.port
  to_port                      = var.port
  ip_protocol                  = "tcp"
}

# The tasks' own group allows egress on 443 only, so without this rule the
# connection leaves the task and is dropped before it reaches the cache.
resource "aws_vpc_security_group_egress_rule" "tasks_to_cache" {
  security_group_id            = var.tasks_security_group_id
  description                  = "Redis to the response cache"
  referenced_security_group_id = aws_security_group.cache.id
  from_port                    = var.port
  to_port                      = var.port
  ip_protocol                  = "tcp"
}

resource "aws_elasticache_cluster" "main" {
  cluster_id           = "${local.prefix}-cache"
  engine               = "redis"
  engine_version       = var.engine_version
  node_type            = var.node_type
  num_cache_nodes      = 1
  parameter_group_name = var.parameter_group_name
  port                 = var.port

  subnet_group_name  = aws_elasticache_subnet_group.main.name
  security_group_ids = [aws_security_group.cache.id]

  # Nothing in here is worth restoring: a cold cache refills itself on the next
  # few questions, and a snapshot would bill S3 storage to preserve answers that
  # the TTL is about to expire anyway.
  snapshot_retention_limit = 0

  # Applied in the window rather than immediately, so a routine parameter change
  # cannot drop connections mid-request.
  apply_immediately = false

  tags = { Name = "${local.prefix}-cache" }
}
