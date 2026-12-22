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

# For the tests: a mock apply replaces the rendered JSON but keeps the statements as written.
output "topic_policy_statements" {
  description = "Actions, service principals and condition keys of each statement of the alarm topic's policy, by sid."
  value = {
    for s in data.aws_iam_policy_document.alarms_topic.statement : s.sid => {
      actions    = sort(s.actions)
      principals = sort(flatten([for p in s.principals : p.identifiers]))
      conditions = sort([for c in s.condition : c.variable])
    }
  }
}
