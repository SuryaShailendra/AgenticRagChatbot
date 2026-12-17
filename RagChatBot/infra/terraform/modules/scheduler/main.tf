# Daily document sync, as a one-off Fargate task.
#
# EventBridge Scheduler -> ecs:RunTask, overriding the container command to
# `python -m app.cli sync`. The same image as the API, so the connector, the
# chunker and the embedder are the ones that were tested, not a second copy.
#
# Why a task rather than a Lambda: embedding a changed corpus can take many
# minutes, past Lambda's 15-minute ceiling, and the work is a long sequence of
# Bedrock calls that benefits from nothing Lambda provides. Compute costs
# nothing between runs either way.

locals {
  prefix = "${var.app_name}-${var.environment}"
}

resource "aws_scheduler_schedule" "sync" {
  name        = "${local.prefix}-document-sync"
  description = "Incremental S3 -> vector store document sync"
  group_name  = "default"

  schedule_expression          = var.schedule_expression
  schedule_expression_timezone = var.timezone

  # Off: a run skipped because the previous one is still going is correct
  # behaviour, not something to catch up on. Two concurrent syncs would double
  # the embedding bill to reach the same end state.
  flexible_time_window {
    mode = "OFF"
  }

  state = var.enabled ? "ENABLED" : "DISABLED"

  target {
    arn      = var.cluster_arn
    role_arn = aws_iam_role.scheduler.arn

    ecs_parameters {
      task_definition_arn = var.task_definition_arn
      launch_type         = "FARGATE"
      task_count          = 1
      propagate_tags      = "TASK_DEFINITION"

      network_configuration {
        subnets          = var.private_subnet_ids
        security_groups  = [var.security_group_id]
        assign_public_ip = false
      }
    }

    # Overrides the long-running API command with the one-off sync.
    input = jsonencode({
      containerOverrides = [
        {
          name    = var.container_name
          command = ["python", "-m", "app.cli", "sync"]
        }
      ]
    })

    retry_policy {
      maximum_retry_attempts       = var.maximum_retry_attempts
      maximum_event_age_in_seconds = 3600
    }

    dead_letter_config {
      arn = aws_sqs_queue.dlq.arn
    }
  }
}

# Without a DLQ a run that could not even be started disappears silently, and
# the index quietly stops being updated with nothing to show for it.
resource "aws_sqs_queue" "dlq" {
  name                      = "${local.prefix}-document-sync-dlq"
  message_retention_seconds = 1209600 # 14 days
  sqs_managed_sse_enabled   = true

  tags = { Name = "${local.prefix}-document-sync-dlq" }
}

resource "aws_iam_role" "scheduler" {
  name = "${local.prefix}-scheduler"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "scheduler.amazonaws.com" }
      # Confused-deputy guard: without it any other account's schedule could
      # ask EventBridge to assume this role.
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.account_id }
      }
    }]
  })
}

resource "aws_iam_role_policy" "scheduler" {
  name = "${local.prefix}-scheduler"
  role = aws_iam_role.scheduler.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "RunTheSyncTask"
        Effect = "Allow"
        Action = ["ecs:RunTask"]
        # The family ARN plus a wildcard matches every revision, so a deploy
        # does not need the policy rewritten.
        Resource = "${var.task_definition_arn}:*"
        Condition = {
          ArnEquals = { "ecs:cluster" = var.cluster_arn }
        }
      },
      {
        # RunTask hands these roles to the task, which is a privilege escalation
        # unless it is scoped to exactly the two roles the task definition names.
        Sid      = "PassTheTaskRoles"
        Effect   = "Allow"
        Action   = ["iam:PassRole"]
        Resource = var.pass_role_arns
        Condition = {
          StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" }
        }
      },
      {
        Sid      = "ReportFailures"
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = aws_sqs_queue.dlq.arn
      },
    ]
  })
}

# Alarms when a start attempt lands in the DLQ. A sync that never ran is
# invisible otherwise -- the API keeps answering, just from a stale index.
resource "aws_cloudwatch_metric_alarm" "dlq" {
  alarm_name          = "${local.prefix}-document-sync-failed"
  alarm_description   = "The daily document sync could not be started; the index is going stale."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.dlq.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"

  alarm_actions = coalesce(var.alarm_actions, [])
}
