output "vpc_id" {
  value = aws_vpc.this.id
}

output "vpc_cidr" {
  value = aws_vpc.this.cidr_block
}

output "public_subnet_ids" {
  value = aws_subnet.public[*].id
}

output "public_subnet_cidrs" {
  description = "CIDRs of the public subnets, where the load balancer nodes live."
  value       = aws_subnet.public[*].cidr_block
}

output "private_subnet_ids" {
  value = aws_subnet.private[*].id
}

output "egress_mode" {
  value = var.egress_mode
}

output "endpoints_enabled" {
  description = "True when the interface endpoints exist (known at plan time, unlike the security group id)."
  value       = local.use_endpoints
}

output "endpoints_security_group_id" {
  description = "Security group of the interface endpoints; null when there are none."
  value       = one(aws_security_group.endpoints[*].id)
}

output "s3_prefix_list_id" {
  description = "Prefix list of the S3 gateway endpoint, for task egress rules (ECR layers are served from S3)."
  value       = aws_vpc_endpoint.s3.prefix_list_id
}

output "nat_gateway_ids" {
  description = "IDs of the NAT gateways; empty with egress_mode = vpc_endpoints."
  value       = aws_nat_gateway.this[*].id
}

output "interface_endpoint_services" {
  description = "Service name of each interface endpoint, keyed by its short name (ecr.api, ecr.dkr, logs, secretsmanager); empty when there are none."
  value       = { for name, endpoint in aws_vpc_endpoint.interface : name => endpoint.service_name }
}
