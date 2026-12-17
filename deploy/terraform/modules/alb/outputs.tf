output "dns_name" {
  value = aws_lb.this.dns_name
}

output "arn_suffix" {
  value = aws_lb.this.arn_suffix
}

output "security_group_id" {
  value = aws_security_group.this.id
}

output "security_group_arn" {
  value = aws_security_group.this.arn
}

output "api_target_group_arn" {
  value = aws_lb_target_group.api.arn
}

output "api_target_group_arn_suffix" {
  value = aws_lb_target_group.api.arn_suffix
}

output "ui_target_group_arn" {
  description = "Null unless expose_ui is true."
  value       = one(aws_lb_target_group.ui[*].arn)
}

output "ui_target_group_arn_suffix" {
  description = "Null unless expose_ui is true."
  value       = one(aws_lb_target_group.ui[*].arn_suffix)
}

output "https_enabled" {
  value = local.https
}

output "oidc_provider_egress_enabled" {
  description = "True when the load balancer may call out to the OIDC identity provider (only while the UI is published)."
  value       = length(aws_vpc_security_group_egress_rule.oidc_provider) == 1
}
