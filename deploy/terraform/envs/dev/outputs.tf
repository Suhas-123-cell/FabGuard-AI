output "alb_dns_name" {
  description = "Public DNS name of the load balancer (reachable only from allowed_cidrs)."
  value       = module.alb.dns_name
}

output "app_url" {
  value = "${module.alb.https_enabled ? "https" : "http"}://${module.alb.dns_name}"
}

output "ecr_repository_url" {
  value = module.ecr.repository_url
}

output "mirror_repository_url" {
  description = "ECR repository the deploy workflow copies the psql image into; null when mirror_database_client_image is false."
  value       = one(module.ecr_mirror[*].repository_url)
}

output "ecs_cluster_name" {
  value = module.ecs.cluster_name
}

output "ecs_service_names" {
  value = module.ecs.service_names
}

output "task_definition_families" {
  value = module.ecs.task_definition_families
}

output "github_deploy_role_arn" {
  description = "Set as the repository variable AWS_DEPLOY_ROLE_ARN to enable .github/workflows/deploy-aws.yml."
  value       = module.iam.github_deploy_role_arn
}

output "seed_bucket_name" {
  description = "Upload runs/<model dir> and data/raw here, then run the seed task."
  value       = module.storage.seed_bucket_name
}

output "role_tokens_secret_arn" {
  description = "Read the producer/analyst/reviewer tokens from here with aws secretsmanager get-secret-value."
  value       = module.secrets.role_tokens_secret_arn
}

output "llm_api_key_secret_arn" {
  value = module.secrets.llm_api_key_secret_arn
}

output "database_master_secret_arn" {
  description = "Secrets Manager secret holding the master {username, password} as JSON. It does not rotate by itself."
  value       = module.database.master_secret_arn
}

output "database_roles_secret_arn" {
  description = "Secrets Manager secret holding the runtime role passwords (api_password, worker_password, ui_password) as JSON."
  value       = module.secrets.database_roles_secret_arn
}

output "alarm_topic_arn" {
  value = module.observability.alarm_topic_arn
}

output "replay_task_network_configuration" {
  description = "Network configuration for aws ecs run-task of the replay task: the UI security group, which reaches the database, EFS and the API."
  value = jsonencode({
    awsvpcConfiguration = {
      subnets        = module.ecs.private_subnet_ids
      securityGroups = [module.ecs.security_group_ids["ui"]]
      assignPublicIp = "DISABLED"
    }
  })
}

output "run_task_network_configuration" {
  description = "Network configuration for aws ecs run-task (migrate and seed tasks); same as the worker service."
  value = jsonencode({
    awsvpcConfiguration = {
      subnets        = module.ecs.private_subnet_ids
      securityGroups = [module.ecs.security_group_ids["worker"]]
      assignPublicIp = "DISABLED"
    }
  })
}
