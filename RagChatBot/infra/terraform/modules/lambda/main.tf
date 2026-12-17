# Jira tool Lambda.
#
# Deliberately outside the VPC: the simulated tracker needs no VPC resources,
# and attaching it would add ENI cold-start latency and consume subnet IPs for
# nothing. A real Jira connector reaching a private endpoint would need
# vpc_config and a NAT route; the handler is the only thing that changes.

locals {
  prefix        = "${var.app_name}-${var.environment}"
  function_name = "${local.prefix}-jira-tool"
}

data "archive_file" "jira_tool" {
  type        = "zip"
  source_dir  = var.source_dir
  output_path = "${path.module}/.build/jira_tool.zip"
}

resource "aws_iam_role" "lambda" {
  name = "${local.prefix}-jira-tool"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

# The log group is created here rather than left to Lambda's implicit creation,
# so retention is set from the start instead of defaulting to "never expire".
resource "aws_cloudwatch_log_group" "lambda" {
  name              = "/aws/lambda/${local.function_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role_policy" "logs" {
  name = "${local.prefix}-jira-tool-logs"
  role = aws_iam_role.lambda.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "${aws_cloudwatch_log_group.lambda.arn}:*"
    }]
  })
}

resource "aws_lambda_function" "jira_tool" {
  function_name = local.function_name
  role          = aws_iam_role.lambda.arn
  handler       = "handler.lambda_handler"
  runtime       = "python3.12"
  architectures = ["arm64"]

  filename         = data.archive_file.jira_tool.output_path
  source_code_hash = data.archive_file.jira_tool.output_base64sha256

  timeout     = var.timeout_seconds
  memory_size = var.memory_mb

  environment {
    variables = {
      APP_ENV = var.environment
    }
  }

  depends_on = [aws_iam_role_policy.logs]

  tags = { Name = local.function_name }
}
