# Role tokens: three distinct random values (the API refuses to start otherwise, and a producer
# must not be able to approve its own output). Generated ephemerally, stored write-only.
ephemeral "random_password" "role_token" {
  for_each = toset(["producer", "analyst", "reviewer"])
  length   = 48
  special  = false
}

resource "aws_secretsmanager_secret" "role_tokens" {
  # checkov:skip=CKV2_AWS_57: Automatic rotation would change the tokens under running tasks, which
  # read them once at start. Rotate on demand by bumping role_token_version and redeploying.
  name                    = "${var.name}/role-tokens"
  description             = "FabGuard producer, analyst and reviewer bearer tokens"
  kms_key_id              = var.kms_key_arn
  recovery_window_in_days = var.recovery_window_in_days
}

resource "aws_secretsmanager_secret_version" "role_tokens" {
  secret_id = aws_secretsmanager_secret.role_tokens.id
  secret_string_wo = jsonencode({
    for role, token in ephemeral.random_password.role_token : role => token.result
  })
  secret_string_wo_version = var.role_token_version
}

# Passwords of the three runtime database roles (fabguard_app for the API, fabguard_worker for the
# worker, fabguard_ui for the UI and the replay task). The role names are fixed in modules/ecs; only the
# passwords are secret. The migrate task creates the roles and sets these passwords from this secret
# (deploy/k8s/base/config/runtime_role.sql), and the services read the same values as PGPASSWORD, so
# neither the plan nor the state ever holds them. The master password is not here and is given to
# the migrate task only.
ephemeral "random_password" "database_role" {
  for_each = toset(["api", "worker", "ui"])
  length   = 40
  special  = false
}

resource "aws_secretsmanager_secret" "database_roles" {
  # checkov:skip=CKV2_AWS_57: Automatic rotation would change the passwords under running tasks, which
  # read them once at start. Rotate on demand: bump database_role_password_version, apply, run the
  # migrate task (it applies the new passwords to the roles), then redeploy the services.
  name                    = "${var.name}/database-roles"
  description             = "FabGuard runtime PostgreSQL role passwords (api, worker, ui) as JSON"
  kms_key_id              = var.kms_key_arn
  recovery_window_in_days = var.recovery_window_in_days
}

resource "aws_secretsmanager_secret_version" "database_roles" {
  secret_id = aws_secretsmanager_secret.database_roles.id
  secret_string_wo = jsonencode({
    for role, password in ephemeral.random_password.database_role : "${role}_password" => password.result
  })
  secret_string_wo_version = var.database_role_password_version
}

# Created empty on purpose: put the key in with `aws secretsmanager put-secret-value`. It never
# passes through Terraform. ECS cannot start a task whose secret has no value, so the README
# lists this as a step to complete before enabling services with a non-offline provider.
resource "aws_secretsmanager_secret" "llm_api_key" {
  # checkov:skip=CKV2_AWS_57: A third-party API key cannot be rotated by AWS; rotate it at the provider.
  count                   = var.create_llm_api_key_secret ? 1 : 0
  name                    = "${var.name}/llm-api-key"
  description             = "FABGUARD_LLM_API_KEY for the worker"
  kms_key_id              = var.kms_key_arn
  recovery_window_in_days = var.recovery_window_in_days
}
