variable "name" {
  type = string
}

variable "vpc_id" {
  type = string
}

variable "subnet_ids" {
  description = "Private subnets that each get an EFS mount target."
  type        = list(string)
}

variable "kms_key_arn" {
  type = string
}

variable "force_destroy_seed_bucket" {
  description = "Allow terraform destroy to delete the seed bucket with its objects."
  type        = bool
  default     = false
}
