output "role_tokens_secret_arn" {
  value = aws_secretsmanager_secret.role_tokens.arn
}

output "database_roles_secret_arn" {
  description = "Secret holding api_password, worker_password and ui_password for the runtime database roles."
  value       = aws_secretsmanager_secret.database_roles.arn
}

output "llm_api_key_secret_arn" {
  description = "Null unless create_llm_api_key_secret is true."
  value       = one(aws_secretsmanager_secret.llm_api_key[*].arn)
}
