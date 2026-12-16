variable "name" {
  type = string
}

variable "vpc_id" {
  type = string
}

variable "subnet_ids" {
  description = "Private subnets for the DB subnet group (at least two AZs)."
  type        = list(string)
}

variable "kms_key_arn" {
  description = "Encrypts storage, Performance Insights, the master secret and the RDS log groups."
  type        = string
}

variable "engine_version" {
  description = "PostgreSQL major version (or a full minor). Migrations need the pgvector extension."
  type        = string
  default     = "16"
}

variable "instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "allocated_storage_gb" {
  type    = number
  default = 20
}

variable "max_allocated_storage_gb" {
  description = "Storage autoscaling ceiling."
  type        = number
  default     = 100
}

variable "database_name" {
  type    = string
  default = "fabguard"
}

variable "master_username" {
  type    = string
  default = "fabguard"
}

variable "multi_az" {
  type    = bool
  default = false
}

variable "backup_retention_days" {
  type    = number
  default = 7
}

variable "deletion_protection" {
  type    = bool
  default = true
}

variable "skip_final_snapshot" {
  description = "Skip the final snapshot on destroy. Leave false for anything you care about."
  type        = bool
  default     = false
}

variable "master_secret_name" {
  description = "Secrets Manager name for the master credentials, for example fabguard/dev/database-master."
  type        = string
}

variable "password_version" {
  description = <<-EOT
    Bump this number to generate a new master password: it is written to the instance and to the
    secret in the same apply. Running tasks keep the old password until they are redeployed, so
    redeploy the services right after (see deploy/terraform/README.md).
  EOT
  type        = number
  default     = 1
}

variable "secret_recovery_window_in_days" {
  description = "Days a deleted master secret stays recoverable. 0 deletes immediately (dev teardown and recreate)."
  type        = number
  default     = 7
}

variable "log_retention_days" {
  description = "Retention of the RDS postgresql and upgrade log groups."
  type        = number
  default     = 30
}

variable "performance_insights_enabled" {
  description = <<-EOT
    Performance Insights with 7-day retention. Off by default: support depends on the engine version
    and the instance class, it was not confirmed for the default db.t4g.micro, and an unsupported
    combination fails the whole apply at the slowest resource. Check the RDS documentation for your
    engine version and instance class before turning it on.
  EOT
  type        = bool
  default     = false
}

variable "monitoring_interval_seconds" {
  description = "Enhanced Monitoring interval. 0 disables it."
  type        = number
  default     = 60
}
