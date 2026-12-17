resource "aws_security_group" "this" {
  name        = "${var.name}-db"
  description = "FabGuard PostgreSQL. Ingress rules are added by the ECS module for each client."
  vpc_id      = var.vpc_id
  tags        = { Name = "${var.name}-db" }
}

resource "aws_db_subnet_group" "this" {
  name       = var.name
  subnet_ids = var.subnet_ids
}

# rds.force_ssl is already on by default for PostgreSQL 15+; it is stated here so the setting is
# reviewable and survives a default change. The statement log threshold keeps slow queries visible.
resource "aws_db_parameter_group" "this" {
  name_prefix = "${var.name}-pg16-"
  family      = "postgres16"
  description = "FabGuard PostgreSQL 16"

  parameter {
    name  = "rds.force_ssl"
    value = "1"
  }

  parameter {
    name  = "log_min_duration_statement"
    value = "1000"
  }

  parameter {
    name  = "log_connections"
    value = "1"
  }

  parameter {
    name  = "log_disconnections"
    value = "1"
  }

  lifecycle {
    create_before_destroy = true
  }
}

data "aws_iam_policy_document" "monitoring_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["monitoring.rds.amazonaws.com"]
    }
  }
}

# Enhanced Monitoring writes to the log group RDSOSMetrics. RDS creates that group itself, once per
# account and region, and every instance in the account shares it, so it is not declared here (a
# second stack, or an account that already has it, would fail to apply). It therefore has no
# retention and no customer-managed key, and it survives a destroy; the README says so.
resource "aws_iam_role" "monitoring" {
  count              = var.monitoring_interval_seconds > 0 ? 1 : 0
  name               = "${var.name}-rds-monitoring"
  assume_role_policy = data.aws_iam_policy_document.monitoring_assume.json
}

resource "aws_iam_role_policy_attachment" "monitoring" {
  count      = var.monitoring_interval_seconds > 0 ? 1 : 0
  role       = aws_iam_role.monitoring[0].name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AmazonRDSEnhancedMonitoringRole"
}

data "aws_partition" "current" {}

# --- Master password --------------------------------------------------------------------------------
# RDS-managed master secrets (manage_master_user_password) rotate on a schedule, about weekly. The
# tasks read PGPASSWORD once, when they start, and the load balancer and ECS health checks use /livez,
# which never touches the database: after a rotation every task would keep running and keep failing
# its database connections until someone redeployed. So the password is generated here instead. It is
# an ephemeral value handed to the instance through the write-only password_wo and written to Secrets
# Manager through secret_string_wo: it is never in the plan or the state, and it changes only when
# password_version is bumped (then redeploy the services; see the README).
ephemeral "random_password" "master" {
  length  = 40
  special = false
}

resource "aws_secretsmanager_secret" "master" {
  # checkov:skip=CKV2_AWS_57: Automatic rotation would change the password under running tasks, which
  # read it once at start. Rotate on demand: bump password_version, apply, then redeploy the services.
  name                    = var.master_secret_name
  description             = "FabGuard PostgreSQL master credentials (username and password), as JSON"
  kms_key_id              = var.kms_key_arn
  recovery_window_in_days = var.secret_recovery_window_in_days
}

resource "aws_secretsmanager_secret_version" "master" {
  secret_id = aws_secretsmanager_secret.master.id
  secret_string_wo = jsonencode({
    username = var.master_username
    password = ephemeral.random_password.master.result
  })
  secret_string_wo_version = var.password_version

  # The password is one ephemeral value per apply, written to the instance and to this secret only
  # when password_version changes. Writing the secret after the instance means a first apply that
  # fails while creating the instance leaves no secret behind, so the retry creates both with the
  # same new password. The reverse failure (instance created, secret write failed) cannot be
  # ordered away: bump database_password_version and apply again (README, "Database password").
  depends_on = [aws_db_instance.this]
}

# RDS creates these log groups itself when log exports are enabled, with no retention and no KMS key,
# and leaves them behind on destroy. Creating them first puts them under the same retention and key
# as every other FabGuard log group and under Terraform's control.
resource "aws_cloudwatch_log_group" "rds" {
  # checkov:skip=CKV_AWS_338: Same retention as the application log groups (log_retention_days, 30 by
  # default) to keep the dev bill down; raise it for anything that needs a year of database logs.
  for_each          = toset(["postgresql", "upgrade"])
  name              = "/aws/rds/instance/${var.name}/${each.key}"
  retention_in_days = var.log_retention_days
  kms_key_id        = var.kms_key_arn
}

resource "aws_db_instance" "this" {
  # checkov:skip=CKV_AWS_161: Password authentication: the services use per-role passwords injected
  # as PGPASSWORD (only the migrate task uses the master password). IAM database authentication
  # would need application code to mint short-lived tokens.
  # checkov:skip=CKV_AWS_353: Performance Insights is a variable (performance_insights_enabled), off by
  # default: support depends on the engine version and instance class and was not confirmed for the
  # default db.t4g.micro. See the variable.
  # checkov:skip=CKV_AWS_157: Multi-AZ is a variable (multi_az). It is off in the dev configuration
  # to halve the instance cost; turn it on for anything that must survive an AZ failure.
  identifier     = var.name
  engine         = "postgres"
  engine_version = var.engine_version
  instance_class = var.instance_class

  db_name  = var.database_name
  username = var.master_username
  port     = 5432

  # Write-only: sent to RDS only when password_version changes, never stored in the plan or state.
  password_wo         = ephemeral.random_password.master.result
  password_wo_version = var.password_version

  allocated_storage     = var.allocated_storage_gb
  max_allocated_storage = var.max_allocated_storage_gb
  storage_type          = "gp3"
  storage_encrypted     = true
  kms_key_id            = var.kms_key_arn

  db_subnet_group_name   = aws_db_subnet_group.this.name
  vpc_security_group_ids = [aws_security_group.this.id]
  parameter_group_name   = aws_db_parameter_group.this.name
  publicly_accessible    = false
  multi_az               = var.multi_az

  backup_retention_period    = var.backup_retention_days
  backup_window              = "03:00-04:00"
  maintenance_window         = "sun:04:30-sun:05:30"
  copy_tags_to_snapshot      = true
  auto_minor_version_upgrade = true
  deletion_protection        = var.deletion_protection
  skip_final_snapshot        = var.skip_final_snapshot
  final_snapshot_identifier  = var.skip_final_snapshot ? null : "${var.name}-final"

  enabled_cloudwatch_logs_exports       = ["postgresql", "upgrade"]
  performance_insights_enabled          = var.performance_insights_enabled
  performance_insights_kms_key_id       = var.performance_insights_enabled ? var.kms_key_arn : null
  performance_insights_retention_period = var.performance_insights_enabled ? 7 : null
  monitoring_interval                   = var.monitoring_interval_seconds
  monitoring_role_arn                   = one(aws_iam_role.monitoring[*].arn)

  depends_on = [aws_iam_role_policy_attachment.monitoring, aws_cloudwatch_log_group.rds]
}
