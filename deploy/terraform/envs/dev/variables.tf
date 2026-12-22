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

variable "private_aws_endpoints" {
  description = "Also create the ECR, CloudWatch Logs and Secrets Manager interface endpoints next to the NAT gateway (about $58/month more) so that only the worker, and only with a non-offline llm_provider, may reach the internet on 443. Without it every task security group allows 0.0.0.0/0:443 because the AWS APIs sit behind the NAT. Ignored with egress_mode = vpc_endpoints, which always has the endpoints."
  type        = bool
  default     = false
}

variable "allowed_cidrs" {
  description = "CIDRs allowed to reach the load balancer. No default; anything wider than /8 (IPv4) or /32 (IPv6) is rejected, which includes 0.0.0.0/0."
  type        = list(string)
}

variable "certificate_arn" {
  description = "ACM certificate for HTTPS. Null serves plain HTTP, which needs allow_plain_http = true."
  type        = string
  default     = null
}

# Read only by its own validation below: it exists to make plain HTTP a choice, so tflint's
# unused-declaration rule does not apply.
# tflint-ignore: terraform_unused_declarations
variable "allow_plain_http" {
  description = <<-EOT
    Accept serving the API over plain HTTP when certificate_arn is null. The producer, analyst and
    reviewer bearer tokens then cross the network unencrypted, so this must be chosen, not inherited:
    default false, and without a certificate the plan fails until it is set to true.
  EOT
  type        = bool
  default     = false

  validation {
    condition     = var.certificate_arn != null || var.allow_plain_http
    error_message = "Set certificate_arn for HTTPS, or set allow_plain_http = true to accept that the API's bearer tokens travel over plain HTTP."
  }
}

variable "expose_ui" {
  description = <<-EOT
    Publish the Streamlit operator UI behind the load balancer. The UI has no authentication of its
    own and its task holds database and API credentials, so this requires certificate_arn (HTTPS) and
    ui_oidc (an OIDC login in front of it). Default false: only the API is published and the UI
    service runs no tasks.
  EOT
  type        = bool
  default     = false

  validation {
    condition     = !var.expose_ui || var.certificate_arn != null
    error_message = "expose_ui requires certificate_arn: the UI and its OIDC session must be served over HTTPS."
  }

  validation {
    condition     = !var.expose_ui || var.ui_oidc != null
    error_message = "expose_ui requires ui_oidc: the UI has no authentication of its own."
  }
}

variable "ui_oidc" {
  description = <<-EOT
    OIDC settings for the login in front of the UI (issuer, the three endpoints, client id and
    secret). Only used when expose_ui is true. The client secret ends up in the Terraform state
    (the listener rule has no write-only argument for it), so keep the state bucket encrypted and
    private, as bootstrap/ sets it up.
  EOT
  type = object({
    issuer                 = string
    authorization_endpoint = string
    token_endpoint         = string
    user_info_endpoint     = string
    client_id              = string
    client_secret          = string
  })
  default   = null
  sensitive = true
}

variable "ui_allow_approve" {
  description = "Give the UI the reviewer token and turn on its Approve button. Leave false: approve through the API."
  type        = bool
  default     = false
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

variable "github_oidc_subject_repository" {
  description = "Repository part of the OIDC `sub` claim for a repository with immutable subjects, owner@<id>/name@<id>: what follows \"repo:\" in sub_claim_prefix from `gh api repos/<owner>/<name>/actions/oidc/customization/sub`. Null uses github_repository."
  type        = string
  default     = null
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
  description = "Image tag the Terraform-managed task definitions reference. The default \"bootstrap\" does not exist in ECR; it is harmless only while enable_services is false. Set it to the tag the deploy workflow pushed before you set enable_services = true."
  type        = string
  default     = "bootstrap"
}

variable "cpu_architecture" {
  type    = string
  default = "X86_64"
}

variable "enable_services" {
  description = "false (the default) creates every service with zero tasks, which is what the first apply needs: the image tagged by image_tag is not in ECR yet and the database has no schema. Set true after the first deploy workflow run (see the README)."
  type        = bool
  default     = false

  validation {
    condition     = !var.enable_services || var.image_tag != "bootstrap"
    error_message = "enable_services = true needs image_tag set to a tag the deploy workflow pushed (sha-<12 characters>). \"bootstrap\" is a placeholder that is not in ECR, so every task would fail to pull it."
  }
}

variable "model_sha256" {
  description = "sha256 of runs/<run>/model.joblib (64 hexadecimal characters), passed to the UI and replay tasks as FABGUARD_MODEL_SHA256. The model is a pickle and those tasks can write its EFS access point, so pin it here. Null leaves the pin unset."
  type        = string
  default     = null

  validation {
    condition     = var.model_sha256 == null || can(regex("^[0-9a-fA-F]{64}$", var.model_sha256))
    error_message = "model_sha256 must be null or 64 hexadecimal characters."
  }
}

variable "seed_image" {
  description = "Image of the one-off seed task (needs the AWS CLI). Null uses the pinned public.ecr.aws image of the ecs module, which needs internet egress. With egress_mode = \"vpc_endpoints\" mirror it into your own ECR repository, set this to that image, and list the repository in mirrored_image_repository_arns."
  type        = string
  default     = null
}

variable "database_client_image" {
  description = "Image with psql for the roles container of the migrate task, pinned by digest. Null (the default) uses the pinned pgvector image of the ecs module, served from the fabguard-mirror repository when mirror_database_client_image is true. An image set here is pulled as written; if it is in an ECR repository of your own, list that repository in mirrored_image_repository_arns."
  type        = string
  default     = null

  validation {
    condition     = var.database_client_image == null || can(regex("@sha256:[0-9a-f]{64}$", var.database_client_image))
    error_message = "database_client_image must be pinned by digest (it must end in @sha256:<64 hex characters>); a tag is not accepted."
  }
}

variable "mirror_database_client_image" {
  description = "true (the default) creates the fabguard-mirror ECR repository and makes the migrate task pull the pinned psql image from it, by the upstream digest. The deploy workflow copies the image there before the first migration. false pulls it from Docker Hub on every deploy, which needs internet egress and is subject to Docker Hub's anonymous pull limit."
  type        = bool
  default     = true
}

variable "mirrored_image_repository_arns" {
  description = "ARNs of the ECR repositories that hold seed_image and database_client_image when they are mirrored (egress_mode = \"vpc_endpoints\"). The task execution role may pull from them, nothing more. Create and fill the repositories yourself; see the README."
  type        = list(string)
  default     = []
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

variable "database_password_version" {
  description = <<-EOT
    Bump to generate a new database master password. It is written to the instance and to its secret
    in one apply, and running tasks keep the old one until the services are redeployed (the deploy
    workflow does that). The password never rotates by itself.
  EOT
  type        = number
  default     = 1
}

variable "database_role_password_version" {
  description = <<-EOT
    Bump to generate new passwords for the three runtime database roles (api, worker, ui). Then run
    the migrate task (it applies them to the roles) and redeploy the services. They never rotate by
    themselves.
  EOT
  type        = number
  default     = 1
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

variable "db_performance_insights" {
  description = "RDS Performance Insights. Off by default: support depends on the instance class and was not confirmed for db.t4g.micro."
  type        = bool
  default     = false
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
