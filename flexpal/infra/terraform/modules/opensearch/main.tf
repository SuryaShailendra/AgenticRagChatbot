# OpenSearch Serverless vector collection.
#
# COST: a collection bills a 2-OCU minimum for indexing and 2 for search —
# roughly USD 700/month at on-demand rates, charged whether or not it is queried.
# The root module gates this behind enable_opensearch, default false.

locals {
  collection_name = substr("${var.app_name}-${var.environment}", 0, 32)
}

resource "aws_opensearchserverless_security_policy" "encryption" {
  name = "${local.collection_name}-enc"
  type = "encryption"

  policy = jsonencode({
    Rules       = [{ ResourceType = "collection", Resource = ["collection/${local.collection_name}"] }]
    AWSOwnedKey = true
  })
}

# Private network: reachable only through the VPC endpoint below.
resource "aws_opensearchserverless_security_policy" "network" {
  name = "${local.collection_name}-net"
  type = "network"

  policy = jsonencode([{
    Rules = [
      { ResourceType = "collection", Resource = ["collection/${local.collection_name}"] },
      { ResourceType = "dashboard", Resource = ["collection/${local.collection_name}"] },
    ]
    AllowFromPublic = false
    SourceVPCEs     = [aws_opensearchserverless_vpc_endpoint.main.id]
  }])
}

# The endpoint needs its own group. Reusing the tasks' group does not work: that
# group admits inbound traffic from the ALB only, so a task's HTTPS request to
# an endpoint sharing it is dropped on arrival and surfaces as a connect
# timeout rather than a refusal.
resource "aws_security_group" "vpce" {
  name        = "${local.collection_name}-vpce"
  description = "OpenSearch Serverless endpoint: HTTPS from the Fargate tasks only"
  vpc_id      = var.vpc_id

  tags = { Name = "${local.collection_name}-vpce" }
}

resource "aws_vpc_security_group_ingress_rule" "vpce_from_tasks" {
  security_group_id            = aws_security_group.vpce.id
  description                  = "HTTPS from the Fargate tasks"
  referenced_security_group_id = var.security_group_id
  from_port                    = 443
  to_port                      = 443
  ip_protocol                  = "tcp"
}

resource "aws_opensearchserverless_vpc_endpoint" "main" {
  name               = "${local.collection_name}-vpce"
  vpc_id             = var.vpc_id
  subnet_ids         = var.private_subnet_ids
  security_group_ids = [aws_security_group.vpce.id]
}

resource "aws_opensearchserverless_access_policy" "data" {
  name = "${local.collection_name}-data"
  type = "data"

  policy = jsonencode([{
    Rules = [
      {
        ResourceType = "index"
        Resource     = ["index/${local.collection_name}/*"]
        Permission   = ["aoss:CreateIndex", "aoss:DescribeIndex", "aoss:ReadDocument", "aoss:WriteDocument", "aoss:UpdateIndex", "aoss:DeleteIndex"]
      },
      {
        ResourceType = "collection"
        Resource     = ["collection/${local.collection_name}"]
        Permission   = ["aoss:CreateCollectionItems", "aoss:DescribeCollectionItems", "aoss:UpdateCollectionItems"]
      },
    ]
    Principal = var.access_principals
  }])
}

resource "aws_opensearchserverless_collection" "main" {
  name        = local.collection_name
  type        = "VECTORSEARCH"
  description = "FlexPal document embeddings"

  # DISABLED drops the floor from 2+2 OCUs to 0.5+0.5 -- about USD 175/month
  # instead of USD 700, which is the difference between a dev environment that
  # can be left running and one that cannot. It removes the standby replica, so
  # an AZ failure interrupts search until the collection recovers. Correct
  # trade for dev; set ENABLED for production.
  standby_replicas = var.standby_replicas

  depends_on = [
    aws_opensearchserverless_security_policy.encryption,
    aws_opensearchserverless_security_policy.network,
  ]
}
