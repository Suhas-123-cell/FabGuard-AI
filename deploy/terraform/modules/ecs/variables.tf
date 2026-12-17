variable "name" {
  description = "Resource name prefix, for example fabguard-dev."
  type        = string
}

variable "region" {
  type = string
}

variable "vpc_id" {
  type = string
}

variable "private_subnet_ids" {
  type = list(string)
}

variable "cluster_name" {
  type = string
}

variable "service_names" {
  description = "ECS service names keyed by api, worker and ui."
  type        = map(string)
}

variable "task_families" {
  description = "Task definition families keyed by api, worker, ui, replay, migrate and seed."
  type        = map(string)
}

# --- Image ---------------------------------------------------------------------------------------

variable "image_repository_url" {
  description = "ECR repository URL without a tag."
  type        = string
}

variable "image_tag" {
  description = <<-EOT
    Tag the Terraform-managed task definitions start from. The ui and replay tasks use it as it is
    (the full image); the api, worker and migrate tasks use <tag>-slim, the Dockerfile's `slim`
    target, which the deploy workflow pushes next to it. The workflow registers new revisions with
    the commit SHA and updates the services, so this only matters for the first apply and when
    Terraform itself registers a new revision. Set it to the tag currently deployed.
  EOT
  type        = string
}

variable "seed_image" {
  description = <<-EOT
    Image for the one-off seed task. It only needs the AWS CLI. Pinned by digest (the multi-arch
    index of 2.44.1). It is pulled from public ECR, so it needs internet egress: with
    egress_mode = "vpc_endpoints" mirror it into your own ECR repository and set this to that URL.
  EOT
  type        = string
  nullable    = false # null (an unset variable passed down from envs/dev) selects the default
  default     = "public.ecr.aws/aws-cli/aws-cli:2.44.1@sha256:376715c9991e3370ee6580edaf4eaf488a4d9a04274b35bd9db76771f9e0d959"
}

variable "model_sha256" {
  description = <<-EOT
    sha256 (64 hexadecimal characters) of the model pickle that the UI and replay tasks load, set as
    FABGUARD_MODEL_SHA256 in both. The pickle runs code when loaded and those tasks can write its EFS
    access point, so the sidecar file beside it is no trust anchor; this value is. Take it from
    runs/<run>/model.joblib.sha256 before the seed upload. Null leaves it unset (sidecar check only).
  EOT
  type        = string
  default     = null

  validation {
    condition     = var.model_sha256 == null || can(regex("^[0-9a-fA-F]{64}$", var.model_sha256))
    error_message = "model_sha256 must be null or 64 hexadecimal characters."
  }
}

variable "cpu_architecture" {
  description = "X86_64 or ARM64. ARM64 is about 20% cheaper but needs a linux/arm64 image."
  type        = string
  default     = "X86_64"

  validation {
    condition     = contains(["X86_64", "ARM64"], var.cpu_architecture)
    error_message = "cpu_architecture must be X86_64 or ARM64."
  }
}

# --- Wiring to the other modules -------------------------------------------------------------------

variable "execution_role_arn" {
  type = string
}

variable "task_role_arns" {
  description = "Task role ARNs keyed api, worker, ui, replay and seed."
  type        = map(string)
}

variable "log_group_names" {
  description = "CloudWatch log group names keyed api, worker, ui, replay, migrate and seed."
  type        = map(string)
}

variable "database_address" {
  type = string
}

variable "database_port" {
  type = number
}

variable "database_name" {
  type = string
}

variable "database_username" {
  type = string
}

variable "database_master_secret_arn" {
  description = "Secrets Manager secret holding the master credentials as JSON; PGPASSWORD of the migrate task (and only that task) is injected from its password key."
  type        = string
}

variable "database_roles_secret_arn" {
  description = <<-EOT
    Secrets Manager secret holding the runtime role passwords as JSON (api_password, worker_password,
    ui_password). The services get their own role's password as PGPASSWORD; the migrate task reads all
    three to set them on the roles it creates.
  EOT
  type        = string
}

variable "database_client_image" {
  description = <<-EOT
    Image with psql for the roles container of the migrate task. The same pgvector image, pinned by
    digest, that compose.yaml and the Kubernetes manifests use (`make sync-pins` keeps the copies
    equal). It must end in @sha256:<digest>. With database_client_mirror_repository_url set, only
    the digest is used and the image comes from that repository; otherwise it is pulled as written
    (from Docker Hub by default, which needs internet egress and is subject to its pull limits).
  EOT
  type        = string
  nullable    = false # null (an unset variable passed down from envs/dev) selects the default
  default     = "pgvector/pgvector:pg16@sha256:e6d8e5e37ceb25639628e11ca011b90ff6f2b7beb9c2698b2575f3b0038a4c30"

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.database_client_image))
    error_message = "database_client_image must be pinned by digest (it must end in @sha256:<64 hex characters>)."
  }
}

variable "database_client_mirror_repository_url" {
  description = <<-EOT
    URL of an ECR repository that holds a copy of database_client_image under the same digest. When
    set, the roles container pulls <this URL>@<digest of database_client_image> and the migrate task
    no longer depends on Docker Hub. The deploy workflow makes the copy. Null pulls
    database_client_image as written.
  EOT
  type        = string
  default     = null
}

variable "database_security_group_id" {
  type = string
}

variable "role_tokens_secret_arn" {
  type = string
}

variable "llm_api_key_secret_arn" {
  description = "Null when the provider is offline."
  type        = string
  default     = null
}

variable "efs_file_system_id" {
  type = string
}

variable "efs_security_group_id" {
  type = string
}

variable "efs_runs_access_point_id" {
  type = string
}

variable "efs_data_access_point_id" {
  type = string
}

variable "seed_bucket_name" {
  type = string
}

variable "alb_security_group_id" {
  type = string
}

variable "load_balancer_cidrs" {
  description = <<-EOT
    Subnet CIDRs the load balancer connects from (the public subnets). The API trusts X-Forwarded-For
    only from these peers (FORWARDED_ALLOW_IPS), so the access log's `client` is the caller's address
    and not the load balancer's. Other peers (the UI, calling the API directly) are not trusted.
  EOT
  type        = list(string)
}

variable "api_target_group_arn" {
  type = string
}

variable "expose_ui" {
  description = "The UI is published behind the load balancer (alb expose_ui). When false the UI service runs no tasks and has no target group."
  type        = bool
  default     = false
}

variable "ui_target_group_arn" {
  description = "Null unless expose_ui is true."
  type        = string
  default     = null
}

variable "ui_allow_approve" {
  description = <<-EOT
    Give the UI the reviewer token and FABGUARD_UI_ALLOW_APPROVE=true, which turns on its Approve
    button. The UI has no login, so anyone who can reach it can then approve tickets. Leave false and
    approve through the API.
  EOT
  type        = bool
  default     = false
}

# --- Runtime configuration -----------------------------------------------------------------------

variable "llm_provider" {
  description = "offline needs no credentials. groq or openai_compatible read the LLM API key secret and need internet egress."
  type        = string
  default     = "offline"

  validation {
    condition     = contains(["offline", "groq", "openai_compatible"], var.llm_provider)
    error_message = "llm_provider must be offline, groq or openai_compatible."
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

variable "log_format" {
  type    = string
  default = "json"
}

variable "container_insights" {
  description = "Enable ECS Container Insights. Adds custom-metric charges; off by default in dev."
  type        = bool
  default     = false
}

# --- Sizing and scaling ------------------------------------------------------------------------------

variable "enable_services" {
  description = "false creates the services with zero tasks (first apply, before seed and migrate have run)."
  type        = bool
  default     = false
}

variable "api_cpu" {
  type    = number
  default = 256
}

variable "api_memory" {
  type    = number
  default = 512
}

variable "api_min_count" {
  type    = number
  default = 1
}

variable "api_max_count" {
  type    = number
  default = 3
}

variable "worker_cpu" {
  type    = number
  default = 512
}

variable "worker_memory" {
  type    = number
  default = 1024
}

variable "worker_count" {
  description = "Worker tasks. One by default; extra workers are safe in principle (database leases) but unmeasured."
  type        = number
  default     = 1
}

variable "worker_use_spot" {
  description = "Run the worker on Fargate Spot. An interrupted investigation is re-claimed after its lease expires."
  type        = bool
  default     = false
}

variable "ui_cpu" {
  type    = number
  default = 512
}

variable "ui_memory" {
  type    = number
  default = 1024
}

variable "ui_count" {
  type    = number
  default = 1
}

# --- Egress ----------------------------------------------------------------------------------------

variable "aws_endpoints_enabled" {
  description = "True when the network module created the interface endpoints (ECR, Logs, Secrets Manager). Then task security groups reach AWS through them instead of 0.0.0.0/0:443."
  type        = bool
  default     = false
}

variable "endpoints_security_group_id" {
  description = "Security group of the interface endpoints. Required when aws_endpoints_enabled."
  type        = string
  default     = null
}

variable "s3_prefix_list_id" {
  description = "Prefix list of the S3 gateway endpoint. Required when aws_endpoints_enabled."
  type        = string
  default     = null
}
