# One customer-managed key for this environment: RDS, EFS, Secrets Manager, ECR, the seed bucket,
# CloudWatch log groups and the alarm topic. A single key keeps the dev bill at about $1/month;
# split it per data class if you need separate key administrators.

data "aws_iam_policy_document" "key" {
  # checkov:skip=CKV_AWS_109: The account-root statement is the standard key-policy anchor. It does
  # not grant access to everyone; it enables IAM policies in this account to grant key use.
  # checkov:skip=CKV_AWS_111: Same statement; write access is governed by the IAM policies of the
  # roles that use the key, each scoped in modules/iam.
  # checkov:skip=CKV_AWS_356: In a key policy "*" as the resource means "this key".
  statement {
    sid       = "EnableIamPolicies"
    actions   = ["kms:*"]
    resources = ["*"]
    principals {
      type        = "AWS"
      identifiers = ["arn:${var.partition}:iam::${var.account_id}:root"]
    }
  }

  statement {
    sid = "CloudWatchLogs"
    actions = [
      "kms:Encrypt*",
      "kms:Decrypt*",
      "kms:ReEncrypt*",
      "kms:GenerateDataKey*",
      "kms:Describe*",
    ]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["logs.${var.region}.amazonaws.com"]
    }
    condition {
      test     = "ArnLike"
      variable = "kms:EncryptionContext:aws:logs:arn"
      values   = ["arn:${var.partition}:logs:${var.region}:${var.account_id}:log-group:*"]
    }
  }

  # EventBridge publishes the "ECS task stopped" notifications to the same encrypted topic. No
  # condition, on purpose: the SNS developer guide ("Managing Amazon SNS encryption keys and costs",
  # docs.aws.amazon.com/sns/latest/dg/sns-key-management.html) says aws:SourceAccount, aws:SourceArn
  # and aws:SourceOrgID in a KMS key policy are not supported for EventBridge-to-encrypted topics.
  statement {
    sid       = "EventBridgePublishToEncryptedTopic"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey*"]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
  }

  statement {
    sid       = "CloudWatchAlarmsPublishToEncryptedTopic"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey*"]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
  }
}

resource "aws_kms_key" "this" {
  description             = "${var.name} data encryption key"
  enable_key_rotation     = true
  deletion_window_in_days = var.deletion_window_in_days
  policy                  = data.aws_iam_policy_document.key.json
}

resource "aws_kms_alias" "this" {
  name          = "alias/${var.name}"
  target_key_id = aws_kms_key.this.key_id
}
