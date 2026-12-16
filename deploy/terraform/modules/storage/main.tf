# What lives where, and why EFS rather than S3 (read from the code, not assumed):
#   * storage.Database.register_artifact copies each replay artifact to
#     <artifact_root>/objects/<sha256> with os.replace and chmod 0444, and resolve_artifact reads it
#     back through pathlib and re-hashes it. The UI writes; the API (at ingest) and the worker (at
#     investigation) read. They need one shared POSIX directory. An S3 backend would be a code change.
#   * The Replay view in the UI loads the trained model (runs/.../model.joblib) and the raw
#     recordings named by manifests/*.json (relative paths under data/). Only the UI reads those.
# Two access points on one file system pin the POSIX identity to the image's uid/gid 10001 and give
# each directory its own IAM grant.

resource "aws_security_group" "efs" {
  name        = "${var.name}-efs"
  description = "FabGuard EFS mount targets. Ingress rules are added by the ECS module for each client."
  vpc_id      = var.vpc_id
  tags        = { Name = "${var.name}-efs" }
}

resource "aws_efs_file_system" "this" {
  creation_token   = var.name
  encrypted        = true
  kms_key_id       = var.kms_key_arn
  performance_mode = "generalPurpose"
  throughput_mode  = "elastic"
  tags             = { Name = var.name }

  lifecycle_policy {
    transition_to_ia = "AFTER_30_DAYS"
  }

  lifecycle_policy {
    transition_to_primary_storage_class = "AFTER_1_ACCESS"
  }
}

resource "aws_efs_backup_policy" "this" {
  file_system_id = aws_efs_file_system.this.id

  backup_policy {
    status = "ENABLED"
  }
}

resource "aws_efs_mount_target" "this" {
  count           = length(var.subnet_ids)
  file_system_id  = aws_efs_file_system.this.id
  subnet_id       = var.subnet_ids[count.index]
  security_groups = [aws_security_group.efs.id]
}

# runs/: model, replay artifacts and the content-addressed objects/ directory.
resource "aws_efs_access_point" "runs" {
  file_system_id = aws_efs_file_system.this.id

  posix_user {
    uid = 10001
    gid = 10001
  }

  root_directory {
    path = "/fabguard/runs"
    creation_info {
      owner_uid   = 10001
      owner_gid   = 10001
      permissions = "0750"
    }
  }

  tags = { Name = "${var.name}-runs" }
}

# data/: raw recordings for the UI's Replay view. Mounted read-only into the UI.
resource "aws_efs_access_point" "data" {
  file_system_id = aws_efs_file_system.this.id

  posix_user {
    uid = 10001
    gid = 10001
  }

  root_directory {
    path = "/fabguard/data"
    creation_info {
      owner_uid   = 10001
      owner_gid   = 10001
      permissions = "0750"
    }
  }

  tags = { Name = "${var.name}-data" }
}

# Resource policy: refuse unencrypted transport. It deliberately has no Allow statement, so access
# is decided by the identity policies in modules/iam (ClientMount/ClientWrite per access point).
data "aws_iam_policy_document" "efs" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["*"]
    resources = [aws_efs_file_system.this.arn]
    principals {
      type        = "AWS"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_efs_file_system_policy" "this" {
  file_system_id = aws_efs_file_system.this.id
  policy         = data.aws_iam_policy_document.efs.json
}

# Seed bucket: you upload the trained model and the recordings here once; a one-off ECS task
# (see modules/ecs, family *-seed) copies them onto EFS. Not a runtime dependency of any service.
resource "aws_s3_bucket" "seed" {
  # checkov:skip=CKV_AWS_18: Access logging to a second bucket is not worth its own bucket for a
  # write-once seed bucket that holds public research data and a model, and no secrets.
  # checkov:skip=CKV_AWS_144: Cross-region replication is out of scope for a seed bucket; the
  # sources are the dataset download scripts and the training run, both reproducible.
  # checkov:skip=CKV2_AWS_62: No consumer needs event notifications from a seed bucket.
  bucket_prefix = "${var.name}-seed-"
  force_destroy = var.force_destroy_seed_bucket
}

resource "aws_s3_bucket_public_access_block" "seed" {
  bucket                  = aws_s3_bucket.seed.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "seed" {
  bucket = aws_s3_bucket.seed.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "seed" {
  bucket = aws_s3_bucket.seed.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "seed" {
  bucket = aws_s3_bucket.seed.id
  rule {
    bucket_key_enabled = true
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = var.kms_key_arn
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "seed" {
  bucket = aws_s3_bucket.seed.id

  rule {
    id     = "housekeeping"
    status = "Enabled"
    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }

    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }
}

data "aws_iam_policy_document" "seed_bucket" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.seed.arn, "${aws_s3_bucket.seed.arn}/*"]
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

resource "aws_s3_bucket_policy" "seed" {
  bucket = aws_s3_bucket.seed.id
  policy = data.aws_iam_policy_document.seed_bucket.json

  depends_on = [aws_s3_bucket_public_access_block.seed]
}
