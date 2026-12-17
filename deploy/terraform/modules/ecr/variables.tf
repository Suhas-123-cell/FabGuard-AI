variable "name" {
  description = "Repository name, for example fabguard-ai."
  type        = string
}

variable "kms_key_arn" {
  type = string
}

variable "force_delete" {
  description = "Allow terraform destroy to delete a repository that still contains images."
  type        = bool
  default     = false
}

variable "max_tagged_images" {
  description = "Keep at most this many tagged images; older ones expire. A deploy pushes two (the full image and <tag>-slim), so the default keeps the last 15 deploys."
  type        = number
  default     = 30
}
