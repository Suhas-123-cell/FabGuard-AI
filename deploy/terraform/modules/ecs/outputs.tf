output "cluster_name" {
  value = aws_ecs_cluster.this.name
}

output "cluster_arn" {
  value = aws_ecs_cluster.this.arn
}

output "service_names" {
  value = var.service_names
}

output "security_group_ids" {
  description = "Task security groups keyed api, worker and ui."
  value       = { for k, g in aws_security_group.task : k => g.id }
}

output "private_subnet_ids" {
  value = var.private_subnet_ids
}

output "task_definition_families" {
  value = { for k, t in aws_ecs_task_definition.this : k => t.family }
}

output "internal_api_url" {
  value = local.api_url
}

output "task_images" {
  description = "Image of the main container of each task definition, by task name."
  value       = { for k, t in aws_ecs_task_definition.this : k => jsondecode(t.container_definitions)[0].image }
}

output "migrate_container_definitions" {
  description = "Rendered container definitions (JSON) of the migrate task: the migrate container, then roles."
  value       = aws_ecs_task_definition.this["migrate"].container_definitions
}

output "seed_container_definitions" {
  description = "Rendered container definitions (JSON) of the seed task."
  value       = aws_ecs_task_definition.this["seed"].container_definitions
}
