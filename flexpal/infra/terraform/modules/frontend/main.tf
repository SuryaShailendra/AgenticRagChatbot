# Static frontend: private S3 bucket, CloudFront with Origin Access Control,
# and the API Gateway as a second origin under /api/*.
#
# The second origin is the point. With the API on the same CloudFront domain,
# the browser calls /api/chat same-origin: no preflight, no CORS configuration
# to keep in step with a changing frontend URL, and no API base URL baked into
# the bundle at build time.

locals {
  prefix      = "${var.app_name}-${var.environment}"
  bucket_name = "${var.app_name}-${var.environment}-frontend-${var.account_id}"
  s3_origin   = "s3-frontend"
  api_origin  = "apigw-backend"
}

resource "aws_s3_bucket" "frontend" {
  bucket = local.bucket_name

  # The bucket holds a build artifact, reproducible from source in a minute, so
  # a destroy should not stop on it. Versioning is on below, which means a
  # destroy would otherwise fail on the non-current versions too.
  force_destroy = true

  tags = { Name = "${local.prefix}-frontend" }
}

# No public access: CloudFront reaches the bucket through OAC, signed with
# SigV4. A public bucket policy would make the origin directly reachable and
# bypass every CloudFront behaviour below.
resource "aws_s3_bucket_public_access_block" "frontend" {
  bucket                  = aws_s3_bucket.frontend.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "frontend" {
  bucket = aws_s3_bucket.frontend.id
  versioning_configuration { status = "Enabled" }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "frontend" {
  bucket = aws_s3_bucket.frontend.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_cloudfront_origin_access_control" "frontend" {
  name                              = "${local.prefix}-frontend-oac"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

# Managed policies, by id, so the console and Terraform agree on them.
data "aws_cloudfront_cache_policy" "optimized" {
  name = "Managed-CachingOptimized"
}

data "aws_cloudfront_cache_policy" "disabled" {
  name = "Managed-CachingDisabled"
}

# Forwards everything except Host. Host must NOT reach API Gateway: it would
# arrive as the CloudFront domain, which the API does not recognise.
data "aws_cloudfront_origin_request_policy" "all_viewer_except_host" {
  name = "Managed-AllViewerExceptHostHeader"
}

resource "aws_cloudfront_distribution" "frontend" {
  enabled             = true
  default_root_object = "index.html"
  comment             = "${local.prefix} frontend"
  price_class         = var.price_class

  origin {
    origin_id                = local.s3_origin
    domain_name              = aws_s3_bucket.frontend.bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.frontend.id
  }

  origin {
    origin_id   = local.api_origin
    domain_name = var.api_domain_name

    custom_origin_config {
      origin_protocol_policy = "https-only"
      http_port              = 80
      https_port             = 443
      origin_ssl_protocols   = ["TLSv1.2"]
      # A model call can take 25s; the default 30s read timeout would cut a
      # slow answer short. 60 is the ceiling without a service quota increase.
      origin_read_timeout = 60
    }
  }

  default_cache_behavior {
    target_origin_id       = local.s3_origin
    viewer_protocol_policy = "redirect-to-https"
    allowed_methods        = ["GET", "HEAD", "OPTIONS"]
    cached_methods         = ["GET", "HEAD"]
    cache_policy_id        = data.aws_cloudfront_cache_policy.optimized.id
    compress               = true
  }

  # The API must never be cached: two users asking the same question would
  # otherwise share an answer, and a POST body is not part of the cache key.
  ordered_cache_behavior {
    path_pattern             = "/api/*"
    target_origin_id         = local.api_origin
    viewer_protocol_policy   = "https-only"
    allowed_methods          = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods           = ["GET", "HEAD"]
    cache_policy_id          = data.aws_cloudfront_cache_policy.disabled.id
    origin_request_policy_id = data.aws_cloudfront_origin_request_policy.all_viewer_except_host.id
    compress                 = true
  }

  # SPA fallback. S3 returns 403 (not 404) for a missing key when OAC is used
  # and ListBucket is not granted, so both are rewritten to the app shell.
  custom_error_response {
    error_code            = 403
    response_code         = 200
    response_page_path    = "/index.html"
    error_caching_min_ttl = 0
  }

  custom_error_response {
    error_code            = 404
    response_code         = 200
    response_page_path    = "/index.html"
    error_caching_min_ttl = 0
  }

  restrictions {
    geo_restriction { restriction_type = "none" }
  }

  viewer_certificate {
    cloudfront_default_certificate = true
  }

  tags = { Name = "${local.prefix}-frontend" }
}

# Scoped to this one distribution: a bare cloudfront.amazonaws.com principal
# would let any distribution in any account read the bucket.
resource "aws_s3_bucket_policy" "frontend" {
  bucket = aws_s3_bucket.frontend.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "AllowCloudFrontRead"
      Effect    = "Allow"
      Principal = { Service = "cloudfront.amazonaws.com" }
      Action    = "s3:GetObject"
      Resource  = "${aws_s3_bucket.frontend.arn}/*"
      Condition = {
        StringEquals = { "AWS:SourceArn" = aws_cloudfront_distribution.frontend.arn }
      }
    }]
  })

  depends_on = [aws_s3_bucket_public_access_block.frontend]
}
