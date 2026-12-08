terraform {
  required_version = ">= 1.5"
  backend "s3" {} # filled in with -backend-config (see README)
  required_providers {
    aws     = { source = "hashicorp/aws", version = "~> 5.0" }
    archive = { source = "hashicorp/archive", version = "~> 2.4" }
    random  = { source = "hashicorp/random", version = "~> 3.6" }
  }
}

variable "region" { default = "eu-north-1" }
variable "alert_email" { type = string }
variable "budget_usd" { default = 10 }
variable "ai_provider" {
  description = "Which managed AI service answers: gemini (default) or bedrock (kept; this account's Bedrock quotas are 0)"
  default     = "gemini"
}
variable "gemini_model" { default = "gemini-3.5-flash-lite" }
variable "bedrock_region" {
  description = "Region for Bedrock calls (Nova Lite and Titan Embeddings V2 both exist in eu-north-1)"
  default     = "eu-north-1"
}
variable "chat_model_id" { default = "amazon.nova-lite-v1:0" }
variable "embed_model_id" { default = "amazon.titan-embed-text-v2:0" }

provider "aws" {
  region = var.region
  default_tags { tags = { Project = "emma-ai-course-assistant" } }
}

data "aws_caller_identity" "me" {}
resource "random_id" "s" { byte_length = 3 }

locals {
  name        = "emma"
  api_fn      = "emma-api"
  ingest_fn   = "emma-ingest"
  alarms      = ["emma-api-errors", "emma-api-5xx"]
  site_origin = "https://${aws_cloudfront_distribution.cdn.domain_name}"
}

# ---------------- Storage: PDFs (private, encrypted, TLS only) ----------------
resource "aws_s3_bucket" "docs" {
  bucket        = "${local.name}-pdfs-${random_id.s.hex}"
  force_destroy = true
}
resource "aws_s3_bucket_public_access_block" "docs" {
  bucket                  = aws_s3_bucket.docs.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}
resource "aws_s3_bucket_server_side_encryption_configuration" "docs" {
  bucket = aws_s3_bucket.docs.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}
resource "aws_s3_bucket_policy" "docs" {
  bucket = aws_s3_bucket.docs.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid = "DenyInsecureTransport", Effect = "Deny", Principal = "*", Action = "s3:*"
      Resource  = [aws_s3_bucket.docs.arn, "${aws_s3_bucket.docs.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
}
resource "aws_s3_bucket_cors_configuration" "docs" {
  bucket = aws_s3_bucket.docs.id
  cors_rule {
    allowed_methods = ["POST"]
    allowed_origins = [local.site_origin]
    allowed_headers = ["*"]
    max_age_seconds = 3000
  }
}
resource "aws_lambda_permission" "s3" {
  statement_id  = "AllowS3"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.ingest.function_name
  principal     = "s3.amazonaws.com"
  source_arn    = aws_s3_bucket.docs.arn
}
resource "aws_s3_bucket_notification" "docs" {
  bucket = aws_s3_bucket.docs.id
  lambda_function {
    lambda_function_arn = aws_lambda_function.ingest.arn
    events              = ["s3:ObjectCreated:*"]
    filter_suffix       = ".pdf"
  }
  depends_on = [aws_lambda_permission.s3]
}

# ---------------- Front end: private S3 + CloudFront (HTTPS CDN) ----------------
resource "aws_s3_bucket" "site" {
  bucket        = "${local.name}-site-${random_id.s.hex}"
  force_destroy = true
}
resource "aws_s3_bucket_public_access_block" "site" {
  bucket                  = aws_s3_bucket.site.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}
resource "aws_s3_bucket_server_side_encryption_configuration" "site" {
  bucket = aws_s3_bucket.site.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}
resource "aws_cloudfront_origin_access_control" "oac" {
  name                              = "${local.name}-oac-${random_id.s.hex}"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}
data "aws_cloudfront_cache_policy" "optimized" { name = "Managed-CachingOptimized" }
resource "aws_cloudfront_distribution" "cdn" {
  enabled             = true
  default_root_object = "index.html"
  origin {
    domain_name              = aws_s3_bucket.site.bucket_regional_domain_name
    origin_id                = "site"
    origin_access_control_id = aws_cloudfront_origin_access_control.oac.id
  }
  default_cache_behavior {
    target_origin_id       = "site"
    viewer_protocol_policy = "redirect-to-https"
    allowed_methods        = ["GET", "HEAD"]
    cached_methods         = ["GET", "HEAD"]
    cache_policy_id        = data.aws_cloudfront_cache_policy.optimized.id
    compress               = true
  }
  restrictions {
    geo_restriction { restriction_type = "none" }
  }
  viewer_certificate { cloudfront_default_certificate = true }
}
resource "aws_s3_bucket_policy" "site" {
  bucket = aws_s3_bucket.site.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid = "CloudFrontRead", Effect = "Allow", Principal = { Service = "cloudfront.amazonaws.com" }
        Action = "s3:GetObject", Resource = "${aws_s3_bucket.site.arn}/*"
        Condition = { StringEquals = { "AWS:SourceArn" = aws_cloudfront_distribution.cdn.arn } }
      },
      {
        Sid = "DenyInsecureTransport", Effect = "Deny", Principal = "*", Action = "s3:*"
        Resource  = [aws_s3_bucket.site.arn, "${aws_s3_bucket.site.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      }
    ]
  })
}
resource "aws_s3_object" "index" {
  bucket        = aws_s3_bucket.site.id
  key           = "index.html"
  source        = "${path.module}/../frontend/index.html"
  etag          = filemd5("${path.module}/../frontend/index.html")
  content_type  = "text/html"
  cache_control = "no-cache"
}
resource "aws_s3_object" "config" {
  bucket        = aws_s3_bucket.site.id
  key           = "config.js"
  content_type  = "application/javascript"
  cache_control = "no-cache"
  content = "window.CONFIG=${jsonencode({
    region   = var.region
    clientId = aws_cognito_user_pool_client.web.id
    api      = aws_apigatewayv2_api.api.api_endpoint
  })};"
}

# ---------------- Managed database: DynamoDB (encrypted at rest by default) ----------------
resource "aws_dynamodb_table" "library" {
  name         = "${local.name}-library"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "user"
  range_key    = "sk"
  attribute {
    name = "user"
    type = "S"
  }
  attribute {
    name = "sk"
    type = "S"
  }
}
resource "aws_dynamodb_table" "chats" {
  name         = "${local.name}-chats"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "user"
  range_key    = "sk"
  attribute {
    name = "user"
    type = "S"
  }
  attribute {
    name = "sk"
    type = "S"
  }
}
resource "aws_dynamodb_table" "qlog" {
  name         = "${local.name}-question-log"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "user"
  range_key    = "ts"
  attribute {
    name = "user"
    type = "S"
  }
  attribute {
    name = "ts"
    type = "S"
  }
}

# ---------------- Secret: Gemini API key (the value is added by hand, never stored in code or Git) ----------------
resource "aws_secretsmanager_secret" "gemini" {
  name                    = "${local.name}/gemini-api-key"
  description             = "Google Gemini API key used by the emma-api Lambda"
  recovery_window_in_days = 0
}

# ---------------- Login: Cognito ----------------
resource "aws_cognito_user_pool" "pool" {
  name                     = "${local.name}-users"
  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]
  password_policy {
    minimum_length    = 8
    require_lowercase = true
    require_uppercase = true
    require_numbers   = true
    require_symbols   = false
  }
}
resource "aws_cognito_user_pool_client" "web" {
  name                          = "web"
  user_pool_id                  = aws_cognito_user_pool.pool.id
  generate_secret               = false
  prevent_user_existence_errors = "ENABLED"
  explicit_auth_flows           = ["ALLOW_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"]
}

# ---------------- IAM: one least-privilege role per function ----------------
data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}
resource "aws_iam_role" "api" {
  name               = "${local.name}-api-role"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}
resource "aws_iam_role_policy" "api" {
  role = aws_iam_role.api.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.api.arn}:*" },
      { Effect = "Allow", Action = ["dynamodb:Query", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"], Resource = aws_dynamodb_table.library.arn },
      { Effect = "Allow", Action = ["dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"], Resource = aws_dynamodb_table.chats.arn },
      { Effect = "Allow", Action = ["dynamodb:Query", "dynamodb:PutItem"], Resource = aws_dynamodb_table.qlog.arn },
      { Effect = "Allow", Action = ["s3:PutObject", "s3:DeleteObject"], Resource = "${aws_s3_bucket.docs.arn}/*" },
      { Effect = "Allow", Action = ["bedrock:InvokeModel"], Resource = ["arn:aws:bedrock:${var.bedrock_region}::foundation-model/${var.chat_model_id}", "arn:aws:bedrock:${var.bedrock_region}::foundation-model/${var.embed_model_id}"] },
      { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = aws_secretsmanager_secret.gemini.arn },
      { Effect = "Allow", Action = ["cloudwatch:GetMetricData", "cloudwatch:DescribeAlarms"], Resource = "*" }
    ]
  })
}
resource "aws_iam_role" "ingest" {
  name               = "${local.name}-ingest-role"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}
resource "aws_iam_role_policy" "ingest" {
  role = aws_iam_role.ingest.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.ingest.arn}:*" },
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${aws_s3_bucket.docs.arn}/*" },
      { Effect = "Allow", Action = ["dynamodb:Query", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"], Resource = aws_dynamodb_table.library.arn },
      { Effect = "Allow", Action = ["bedrock:InvokeModel"], Resource = "arn:aws:bedrock:${var.bedrock_region}::foundation-model/${var.embed_model_id}" }
    ]
  })
}

# ---------------- Compute: two serverless functions from one zip ----------------
resource "aws_cloudwatch_log_group" "api" {
  name              = "/aws/lambda/${local.api_fn}"
  retention_in_days = 14
}
resource "aws_cloudwatch_log_group" "ingest" {
  name              = "/aws/lambda/${local.ingest_fn}"
  retention_in_days = 14
}
data "archive_file" "code" {
  type        = "zip"
  source_dir  = "${path.module}/../backend"
  output_path = "${path.module}/code.zip"
  excludes    = ["__pycache__"]
}
resource "aws_lambda_function" "api" {
  function_name    = local.api_fn
  role             = aws_iam_role.api.arn
  handler          = "app.api_handler"
  runtime          = "python3.11"
  architectures    = ["arm64"]
  filename         = data.archive_file.code.output_path
  source_code_hash = data.archive_file.code.output_base64sha256
  timeout          = 28
  memory_size      = 512
  environment {
    variables = {
      LIBRARY      = aws_dynamodb_table.library.name
      CHATS        = aws_dynamodb_table.chats.name
      QLOG         = aws_dynamodb_table.qlog.name
      DOCS_BUCKET  = aws_s3_bucket.docs.id
      AI_PROVIDER    = var.ai_provider
      GEMINI_MODEL   = var.gemini_model
      GEMINI_SECRET  = aws_secretsmanager_secret.gemini.arn
      BEDROCK_REGION = var.bedrock_region
      CHAT_MODEL   = var.chat_model_id
      EMBED_MODEL  = var.embed_model_id
      API_FUNCTION = local.api_fn
      API_ID       = aws_apigatewayv2_api.api.id
      ALARMS       = join(",", local.alarms)
    }
  }
  depends_on = [aws_cloudwatch_log_group.api]
}
resource "aws_lambda_function" "ingest" {
  function_name    = local.ingest_fn
  role             = aws_iam_role.ingest.arn
  handler          = "app.ingest_handler"
  runtime          = "python3.11"
  architectures    = ["arm64"]
  filename         = data.archive_file.code.output_path
  source_code_hash = data.archive_file.code.output_base64sha256
  timeout          = 300
  memory_size      = 1024
  environment {
    variables = {
      LIBRARY     = aws_dynamodb_table.library.name
      EMBED_MODEL    = var.embed_model_id
      BEDROCK_REGION = var.bedrock_region
      AI_PROVIDER    = var.ai_provider
    }
  }
  depends_on = [aws_cloudwatch_log_group.ingest]
}

# ---------------- API: HTTPS, JWT-protected, throttled ----------------
resource "aws_apigatewayv2_api" "api" {
  name          = "${local.name}-api"
  protocol_type = "HTTP"
  cors_configuration {
    allow_origins = [local.site_origin]
    allow_methods = ["GET", "POST", "DELETE", "OPTIONS"]
    allow_headers = ["authorization", "content-type"]
  }
}
resource "aws_apigatewayv2_authorizer" "jwt" {
  api_id           = aws_apigatewayv2_api.api.id
  authorizer_type  = "JWT"
  name             = "cognito"
  identity_sources = ["$request.header.Authorization"]
  jwt_configuration {
    audience = [aws_cognito_user_pool_client.web.id]
    issuer   = "https://cognito-idp.${var.region}.amazonaws.com/${aws_cognito_user_pool.pool.id}"
  }
}
resource "aws_apigatewayv2_integration" "api" {
  api_id                 = aws_apigatewayv2_api.api.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.api.invoke_arn
  payload_format_version = "2.0"
  timeout_milliseconds   = 29000
}
resource "aws_apigatewayv2_route" "r" {
  for_each = toset([
    "POST /chat", "GET /sessions", "GET /sessions/{id}", "DELETE /sessions/{id}",
    "GET /docs", "POST /docs/upload-url", "DELETE /docs", "GET /log", "GET /metrics"
  ])
  api_id             = aws_apigatewayv2_api.api.id
  route_key          = each.value
  target             = "integrations/${aws_apigatewayv2_integration.api.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.jwt.id
}
resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.api.id
  name        = "$default"
  auto_deploy = true
  default_route_settings {
    throttling_rate_limit  = 50
    throttling_burst_limit = 100
  }
}
resource "aws_lambda_permission" "api" {
  statement_id  = "AllowAPI"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.api.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.api.execution_arn}/*/*"
}

# ---------------- Monitoring: dashboard + alarms -> email, and a budget alert ----------------
resource "aws_sns_topic" "alerts" { name = "${local.name}-alerts" }
resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}
resource "aws_cloudwatch_metric_alarm" "errors" {
  alarm_name          = local.alarms[0]
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = local.api_fn }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 3
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  depends_on          = [aws_lambda_function.api]
}
resource "aws_cloudwatch_metric_alarm" "api5xx" {
  alarm_name          = local.alarms[1]
  namespace           = "AWS/ApiGateway"
  metric_name         = "5xx"
  dimensions          = { ApiId = aws_apigatewayv2_api.api.id }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 5
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}
resource "aws_cloudwatch_dashboard" "d" {
  dashboard_name = local.name
  dashboard_body = jsonencode({
    widgets = [
      { type = "metric", x = 0, y = 0, width = 12, height = 6, properties = { title = "API requests and 5xx errors", region = var.region, period = 60, stat = "Sum",
      metrics = [["AWS/ApiGateway", "Count", "ApiId", aws_apigatewayv2_api.api.id], [".", "5xx", ".", "."]] } },
      { type = "metric", x = 12, y = 0, width = 12, height = 6, properties = { title = "Lambda invocations, errors and concurrency", region = var.region, period = 60, stat = "Sum",
      metrics = [["AWS/Lambda", "Invocations", "FunctionName", local.api_fn], [".", "Errors", ".", "."], [".", "ConcurrentExecutions", ".", ".", { stat = "Maximum" }]] } },
      { type = "metric", x = 0, y = 6, width = 12, height = 6, properties = { title = "Response time (p95, ms)", region = var.region, period = 60, stat = "p95",
      metrics = [["AWS/ApiGateway", "Latency", "ApiId", aws_apigatewayv2_api.api.id]] } },
      { type = "metric", x = 12, y = 6, width = 12, height = 6, properties = { title = "Questions saved (DynamoDB writes)", region = var.region, period = 60, stat = "Sum",
      metrics = [["AWS/DynamoDB", "ConsumedWriteCapacityUnits", "TableName", aws_dynamodb_table.qlog.name]] } }
    ]
  })
}
resource "aws_budgets_budget" "monthly" {
  name         = "${local.name}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }
}

output "site_url" { value = "https://${aws_cloudfront_distribution.cdn.domain_name}" }
output "api_url" { value = aws_apigatewayv2_api.api.api_endpoint }
output "client_id" { value = aws_cognito_user_pool_client.web.id }
output "user_pool_id" { value = aws_cognito_user_pool.pool.id }
output "docs_bucket" { value = aws_s3_bucket.docs.id }
output "gemini_secret_name" { value = aws_secretsmanager_secret.gemini.name }
