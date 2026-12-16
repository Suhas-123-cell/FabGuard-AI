variable "name" {
  type = string
}

variable "region" {
  type = string
}

variable "vpc_cidr" {
  description = "VPC CIDR. Split into four /20 subnets (two public, two private)."
  type        = string
  default     = "10.20.0.0/16"

  validation {
    condition     = can(cidrhost(var.vpc_cidr, 0)) && tonumber(split("/", var.vpc_cidr)[1]) <= 18
    error_message = "vpc_cidr must be a valid CIDR no smaller than a /18 so it can be split into /20 subnets."
  }
}

variable "availability_zones" {
  description = "Exactly two availability zone names."
  type        = list(string)

  validation {
    condition     = length(var.availability_zones) == 2
    error_message = "Provide exactly two availability zones."
  }
}

variable "egress_mode" {
  description = <<-EOT
    How private subnets reach AWS APIs and the internet.
      single_nat    - one NAT gateway in the first public subnet (about $33/month plus data).
                      Tasks can reach any internet endpoint, for example an LLM provider.
                      Egress is lost if that AZ fails.
      vpc_endpoints - no NAT gateway. Interface endpoints for ECR, CloudWatch Logs and Secrets
                      Manager plus a free S3 gateway endpoint. No path to the internet, so the
                      worker can only use FABGUARD_LLM_PROVIDER=offline. Four interface endpoints
                      in two AZs cost about $58/month, more than one NAT gateway at this scale.
  EOT
  type        = string
  default     = "single_nat"

  validation {
    condition     = contains(["single_nat", "vpc_endpoints"], var.egress_mode)
    error_message = "egress_mode must be single_nat or vpc_endpoints."
  }
}

variable "interface_endpoints_with_nat" {
  description = <<-EOT
    Also create the four interface endpoints (ECR api and dkr, CloudWatch Logs, Secrets Manager) when
    egress_mode is single_nat, about $58/month more. With them, the ECS task security groups reach
    the AWS APIs through the endpoints and the S3 gateway endpoint only, and just the worker (and only
    with a non-offline LLM provider) keeps a 0.0.0.0/0:443 rule. Without them the AWS APIs are reached
    through the NAT gateway at public addresses, which a security group cannot name, so every task
    needs 0.0.0.0/0:443. Ignored when egress_mode is vpc_endpoints, which always creates them.
  EOT
  type        = bool
  default     = false
}

variable "kms_key_arn" {
  description = "Key used to encrypt the VPC flow log group."
  type        = string
}

variable "flow_log_traffic_type" {
  description = "ACCEPT, REJECT or ALL. REJECT keeps dev ingestion cost near zero; use ALL for forensics."
  type        = string
  default     = "REJECT"

  validation {
    condition     = contains(["ACCEPT", "REJECT", "ALL"], var.flow_log_traffic_type)
    error_message = "flow_log_traffic_type must be ACCEPT, REJECT or ALL."
  }
}

variable "flow_log_retention_days" {
  type    = number
  default = 14
}
