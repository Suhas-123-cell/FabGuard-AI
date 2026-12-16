variable "name" {
  description = "Secret name prefix, for example fabguard/dev."
  type        = string
}

variable "kms_key_arn" {
  type = string
}

variable "role_token_version" {
  description = <<-EOT
    Bump this number to generate and store three new role tokens. The tokens are produced by an
    ephemeral resource and written through a write-only argument, so they never enter the plan or
    the Terraform state. Running services keep the old tokens until they are redeployed.
  EOT
  type        = number
  default     = 1
}

variable "database_role_password_version" {
  description = <<-EOT
    Bump this number to generate and store three new runtime database role passwords (api, worker,
    ui). They come from an ephemeral resource and a write-only argument, so they never enter the plan
    or the state. The roles keep their old passwords until the migrate task runs again, and running
    services keep theirs until they are redeployed.
  EOT
  type        = number
  default     = 1
}

variable "create_llm_api_key_secret" {
  description = "Create an empty secret for FABGUARD_LLM_API_KEY. Needed only when the provider is not offline."
  type        = bool
  default     = false
}

variable "recovery_window_in_days" {
  description = "Days a deleted secret stays recoverable. 0 deletes immediately (useful for dev teardown and recreate)."
  type        = number
  default     = 7
}
