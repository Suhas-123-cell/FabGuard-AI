# One-time bootstrap for the remote state of envs/dev. It uses LOCAL state on purpose (the bucket
# cannot hold the state that creates it); that state contains no secrets, only the bucket name.
# Keep terraform.tfstate from this directory somewhere safe, or re-import the bucket if you lose it.

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      Project   = "fabguard-ai"
      ManagedBy = "terraform"
      Purpose   = "terraform-state"
    }
  }
}

data "aws_caller_identity" "current" {}

resource "aws_s3_bucket" "state" {
  # checkov:skip=CKV_AWS_18: Access logging would need a second bucket that also needs logging;
  # state access is audited through CloudTrail data events instead if you enable them.
  # checkov:skip=CKV_AWS_144: Cross-region replication is out of scope for dev state. Versioning
  # keeps every state revision, and the state can be rebuilt with terraform import.
  # checkov:skip=CKV_AWS_145: SSE-S3 (AES-256) is used. The state is readable only through IAM; a
  # customer-managed key would add a second permission to manage for every reader.
  # checkov:skip=CKV2_AWS_62: No consumer needs event notifications from the state bucket.
  bucket        = "fabguard-tfstate-${data.aws_caller_identity.current.account_id}-${var.aws_region}"
  force_destroy = var.force_destroy
}

resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration {
    status = "Enabled"
  }
}

# trivy:ignore:AWS-0132 SSE-S3 is deliberate for the state bucket; see the CKV_AWS_145 note above.
resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    bucket_key_enabled = true
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "state" {
  bucket = aws_s3_bucket.state.id

  rule {
    id     = "expire-old-state-versions"
    status = "Enabled"
    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }

    noncurrent_version_expiration {
      noncurrent_days = 90
    }
  }
}

data "aws_iam_policy_document" "state" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.state.arn, "${aws_s3_bucket.state.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "state" {
  bucket = aws_s3_bucket.state.id
  policy = data.aws_iam_policy_document.state.json

  depends_on = [aws_s3_bucket_public_access_block.state]
}
