# Document source bucket.
#
# The corpus the RAG index is built from. Upload Confluence exports, claim files
# and policies here; the scheduled sync job reads them and keeps the vector
# store in step. The first path segment of each key is the source system:
#
#   confluence/ENG/deployment-process.md
#   claims/2026/CLM-11987.md
#   policies/data-retention.md

locals {
  prefix      = "${var.app_name}-${var.environment}"
  bucket_name = "${var.app_name}-${var.environment}-documents-${var.account_id}"
}

resource "aws_s3_bucket" "documents" {
  bucket = local.bucket_name

  # Set so `terraform destroy` does not strand the stack on a non-empty bucket.
  # The documents are the source of truth for the index, so think before
  # destroying: the index can be rebuilt from the bucket, not the other way
  # round. Versioning below is the safety net for an accidental overwrite.
  force_destroy = var.force_destroy

  tags = { Name = "${local.prefix}-documents" }
}

resource "aws_s3_bucket_public_access_block" "documents" {
  bucket                  = aws_s3_bucket.documents.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# A document is the input to an embedding that costs money to recompute and to
# an answer a user may act on, so an overwrite must be recoverable.
resource "aws_s3_bucket_versioning" "documents" {
  bucket = aws_s3_bucket.documents.id
  versioning_configuration { status = "Enabled" }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "documents" {
  bucket = aws_s3_bucket.documents.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

# Old versions are kept for a month, then expired: long enough to undo a bad
# upload, short enough that the bucket does not grow without limit.
resource "aws_s3_bucket_lifecycle_configuration" "documents" {
  bucket = aws_s3_bucket.documents.id

  rule {
    id     = "expire-noncurrent-versions"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 30
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  depends_on = [aws_s3_bucket_versioning.documents]
}
