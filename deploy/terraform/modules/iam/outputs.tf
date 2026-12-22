output "execution_role_arn" {
  value = aws_iam_role.execution.arn
}

output "task_role_arns" {
  description = "Task role ARNs keyed api, worker, ui, replay and seed."
  value       = { for k, r in aws_iam_role.task : k => r.arn }
}

output "github_deploy_role_arn" {
  value = aws_iam_role.github_deploy.arn
}

output "execution_role_secret_arns" {
  description = "Secrets Manager secrets the task execution role may read."
  value       = var.secret_arns
}

output "execution_role_image_repository_arns" {
  description = "ECR repositories the task execution role may pull from."
  value       = local.execution_pull_repository_arns
}

# For the tests: a mock apply replaces the rendered JSON but keeps the statements as written.
output "github_trust_conditions" {
  description = "Values of each condition of the deploy role's trust policy, by claim."
  value       = { for c in data.aws_iam_policy_document.github_assume.statement[0].condition : c.variable => c.values }
}
