variable "name" {
  type = string
}

variable "partition" {
  type = string
}

variable "region" {
  type = string
}

variable "account_id" {
  type = string
}

variable "kms_key_arn" {
  type = string
}

variable "ecr_repository_arn" {
  type = string
}

variable "mirrored_image_repository_arns" {
  description = "ARNs of further ECR repositories the task execution role may pull from: the mirrors of the pgvector (psql) and AWS CLI images that egress_mode = \"vpc_endpoints\" needs. Pull only; the repositories are created and filled outside Terraform."
  type        = list(string)
  default     = []
}

variable "log_group_arns" {
  description = "Log group ARNs keyed api, worker, ui, migrate, seed."
  type        = map(string)
}

variable "secret_arns" {
  description = "Every Secrets Manager ARN the execution role may read (database master, role tokens, optional LLM key)."
  type        = list(string)
}

variable "efs_file_system_arn" {
  type = string
}

variable "efs_runs_access_point_arn" {
  type = string
}

variable "efs_data_access_point_arn" {
  type = string
}

variable "seed_bucket_arn" {
  type = string
}

variable "cluster_name" {
  type = string
}

variable "service_names" {
  description = "ECS service names keyed by api, worker and ui."
  type        = map(string)
}

variable "task_families" {
  description = "Task definition family names keyed by api, worker, ui, replay, migrate and seed."
  type        = map(string)
}

variable "alb_security_group_arn" {
  description = "The deploy role may add and remove a temporary ingress rule on this group for the post-deploy smoke test."
  type        = string
}

variable "github_repository" {
  description = "owner/name of the GitHub repository allowed to assume the deploy role."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repository))
    error_message = "github_repository must look like owner/name."
  }
}

variable "github_oidc_subject_repository" {
  description = <<-EOT
    The repository part of the token's `sub` claim, when it is not owner/name: repositories with
    immutable subjects issue owner@<owner id>/name@<repository id>. It is what follows "repo:" in
    sub_claim_prefix from `gh api repos/<owner>/<name>/actions/oidc/customization/sub`. Used only in
    the sub condition. Null uses github_repository.
  EOT
  type        = string
  default     = null

  validation {
    condition     = var.github_oidc_subject_repository == null || can(regex("^[A-Za-z0-9_.-]+@[0-9]+/[A-Za-z0-9_.-]+@[0-9]+$", var.github_oidc_subject_repository))
    error_message = "github_oidc_subject_repository must look like owner@123/name@456, without the leading \"repo:\"."
  }

  validation {
    condition     = var.github_oidc_subject_repository == null || try(replace(var.github_oidc_subject_repository, "/@[0-9]+/", "") == var.github_repository, false)
    error_message = "github_oidc_subject_repository must name the same owner and repository as github_repository."
  }
}

variable "github_environment" {
  description = <<-EOT
    Name of the GitHub Environment whose jobs may assume the deploy role. The OIDC subject of such a
    job is repo:<repository>:environment:<name> (see github_oidc_subject_repository). Configure required reviewers and a deployment
    branch policy on that environment, or the trust only narrows the role to one repository.
  EOT
  type        = string
  default     = "dev"

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+$", var.github_environment))
    error_message = "github_environment must be a plain GitHub Environment name (letters, digits, _ . -)."
  }
}

variable "github_deploy_workflow" {
  description = "File name, under .github/workflows, of the only workflow whose jobs may assume the deploy role."
  type        = string
  default     = "deploy-aws.yml"

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+\\.ya?ml$", var.github_deploy_workflow))
    error_message = "github_deploy_workflow must be a workflow file name such as deploy-aws.yml."
  }
}

variable "github_deploy_refs" {
  description = <<-EOT
    Git refs the deploy workflow may run from, matched exactly against the token's job_workflow_ref
    claim. The default is main only. Add a ref such as refs/tags/v1.2.3 only if everyone who can push
    it is trusted to deploy: the workflow file is read from that ref.
  EOT
  type        = list(string)
  default     = ["refs/heads/main"]

  validation {
    condition     = length(var.github_deploy_refs) > 0 && alltrue([for ref in var.github_deploy_refs : can(regex("^refs/(heads|tags)/[^*?]+$", ref))])
    error_message = "github_deploy_refs needs at least one full ref (refs/heads/... or refs/tags/...) without wildcards."
  }
}

variable "deploy_push_repository_arns" {
  description = "ARNs of further ECR repositories the deploy role may push to: the mirror of the psql image, which the deploy workflow fills."
  type        = list(string)
  default     = []
}

variable "create_github_oidc_provider" {
  description = "Create the account-wide GitHub OIDC identity provider. Set false if the account already has one and pass its ARN."
  type        = bool
  default     = true
}

variable "existing_github_oidc_provider_arn" {
  type    = string
  default = null
}
