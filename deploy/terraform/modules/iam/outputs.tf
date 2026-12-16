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
