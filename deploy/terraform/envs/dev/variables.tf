variable "aws_region" {
  type    = string
  default = "us-east-1"
}

variable "environment" {
  type    = string
  default = "dev"
}

variable "availability_zones" {
  description = "Two AZ names. Null looks up the first two available in the region (needs AWS credentials at plan time)."
  type        = list(string)
  default     = null
}

variable "vpc_cidr" {
  type    = string
  default = "10.20.0.0/16"
}

variable "egress_mode" {
  description = "single_nat (about $33/month, internet egress) or vpc_endpoints (about $58/month, no internet egress). See the README cost table."
  type        = string
  default     = "single_nat"
}

variable "allowed_cidrs" {
  description = "CIDRs allowed to reach the load balancer. No default; 0.0.0.0/0 is rejected."
  type        = list(string)
}

variable "certificate_arn" {
  description = "ACM certificate for HTTPS. Null serves plain HTTP (dev only)."
  type        = string
  default     = null
}

variable "alarm_email" {
  description = "E-mail address for alarm notifications. Empty skips the subscription."
  type        = string
  default     = ""
}

variable "github_repository" {
  description = "owner/name allowed to assume the deploy role, for example Suhas-123-cell/FabGuard-AI."
  type        = string
}

variable "create_github_oidc_provider" {
  description = "Set false if this account already has a token.actions.githubusercontent.com provider, and set existing_github_oidc_provider_arn."
  type        = bool
  default     = true
}

variable "existing_github_oidc_provider_arn" {
  type    = string
  default = null
}

variable "image_tag" {
  description = "Image tag the Terraform-managed task definitions reference. Set it to the tag currently deployed."
  type        = string
  default     = "bootstrap"
}

variable "cpu_architecture" {
  type    = string
  default = "X86_64"
}

variable "enable_services" {
  description = "false creates every service with zero tasks. Use it for the first apply (see the README)."
  type        = bool
  default     = true
}

variable "llm_provider" {
  description = "offline, groq or openai_compatible. A provider other than offline needs the LLM API key secret filled in and internet egress (single_nat)."
  type        = string
  default     = "offline"

  validation {
    condition     = contains(["offline", "groq", "openai_compatible"], var.llm_provider)
    error_message = "llm_provider must be offline, groq or openai_compatible."
  }

  validation {
    condition     = var.llm_provider == "offline" || var.egress_mode == "single_nat"
    error_message = "A non-offline llm_provider needs internet egress; use egress_mode = \"single_nat\" or llm_provider = \"offline\"."
  }
}

variable "llm_model" {
  type    = string
  default = "openai/gpt-oss-20b"
}

variable "llm_base_url" {
  type    = string
  default = "https://api.groq.com/openai/v1"
}

variable "role_token_version" {
  description = "Bump to rotate the producer, analyst and reviewer tokens."
  type        = number
  default     = 1
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "db_multi_az" {
  type    = bool
  default = false
}

variable "db_allocated_storage_gb" {
  type    = number
  default = 20
}

variable "deletion_protection" {
  description = "Protects the database and load balancer from deletion. Set false before terraform destroy."
  type        = bool
  default     = true
}

variable "skip_final_snapshot" {
  description = "Skip the final RDS snapshot on destroy."
  type        = bool
  default     = false
}

variable "destroy_data_on_teardown" {
  description = "Allow terraform destroy to delete the ECR repository and the seed bucket together with their contents, and delete secrets without a recovery window."
  type        = bool
  default     = false
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "api_min_count" {
  type    = number
  default = 1
}

variable "api_max_count" {
  type    = number
  default = 3
}

variable "worker_use_spot" {
  type    = bool
  default = false
}
