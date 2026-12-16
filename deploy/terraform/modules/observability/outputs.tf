output "log_group_names" {
  description = "Log group name keyed by api, worker, ui, migrate and seed."
  value       = { for k, g in aws_cloudwatch_log_group.app : k => g.name }
}

output "log_group_arns" {
  value = { for k, g in aws_cloudwatch_log_group.app : k => g.arn }
}

output "alarm_topic_arn" {
  value = aws_sns_topic.alarms.arn
}
