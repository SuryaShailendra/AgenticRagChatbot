# Evaluation results live in their OWN bucket, not a prefix of the documents
# bucket. The nightly sync lists the documents bucket and ingests everything it
# finds, so a report written there would be chunked, embedded and become
# retrievable -- the eval's own output would start answering users' questions.
resource "aws_s3_bucket" "results" {
  bucket        = "${var.name_prefix}-eval-${var.account_id}"
  force_destroy = true
  tags          = var.tags
}

resource "aws_s3_bucket_public_access_block" "results" {
  bucket                  = aws_s3_bucket.results.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "results" {
  bucket = aws_s3_bucket.results.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

# Reports are small JSON and worth keeping: comparing a regression against last
# month's run is the whole point of storing them.
resource "aws_s3_bucket_lifecycle_configuration" "results" {
  bucket = aws_s3_bucket.results.id
  rule {
    id     = "expire-old-reports"
    status = "Enabled"
    filter {}
    expiration { days = 365 }
  }
}

resource "aws_iam_role_policy" "results_write" {
  name = "${var.name_prefix}-eval-results"
  role = element(reverse(split("/", var.task_role_arn)), 0)

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = "${aws_s3_bucket.results.arn}/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.results.arn
      },
    ]
  })
}

# A task definition of its own rather than a command override on the service's:
# the eval image carries the RAGAS toolchain, which the serving image does not.
resource "aws_ecs_task_definition" "eval" {
  family                   = "${var.name_prefix}-eval"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.task_cpu
  memory                   = var.task_memory
  execution_role_arn       = var.task_execution_role_arn
  task_role_arn            = var.task_role_arn
  tags                     = var.tags

  container_definitions = jsonencode([
    {
      name      = var.container_name
      image     = var.image
      essential = true
      # Overridden at run time; this is what a bare run-task does.
      command = ["python", "-m", "app.cli", "ragas"]
      environment = [
        for key, value in merge(
          var.environment_variables,
          { EVAL_RESULTS_BUCKET = aws_s3_bucket.results.id },
        ) : { name = key, value = tostring(value) }
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = var.log_group_name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "eval"
        }
      }
    }
  ])
}
