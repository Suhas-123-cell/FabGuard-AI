output "address" {
  value = aws_db_instance.this.address
}

output "port" {
  value = aws_db_instance.this.port
}

output "database_name" {
  value = aws_db_instance.this.db_name
}

output "master_username" {
  value = aws_db_instance.this.username
}

output "master_secret_arn" {
  description = "Secrets Manager secret holding {username, password} as JSON (written by Terraform; it does not rotate by itself)."
  # The version carries the secret ARN; reading it from the version makes consumers wait until
  # the value has been written. The instance does not use an RDS-managed secret, so
  # aws_db_instance.this.master_user_secret is empty and must not be indexed.
  value = aws_secretsmanager_secret_version.master.secret_arn
}

output "security_group_id" {
  value = aws_security_group.this.id
}

output "identifier" {
  value = aws_db_instance.this.identifier
}
