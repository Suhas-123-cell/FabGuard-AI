output "key_arn" {
  value = aws_kms_key.this.arn
}

output "key_id" {
  value = aws_kms_key.this.key_id
}

# For the tests: a mock apply replaces the rendered JSON but keeps the statements as written.
output "key_policy_statements" {
  description = "Actions, service principals and condition keys of each statement of the key policy, by sid."
  value = {
    for s in data.aws_iam_policy_document.key.statement : s.sid => {
      actions    = sort(s.actions)
      principals = sort(flatten([for p in s.principals : p.identifiers]))
      conditions = sort([for c in s.condition : c.variable])
    }
  }
}
