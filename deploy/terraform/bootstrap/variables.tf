variable "aws_region" {
  type    = string
  default = "us-east-1"
}

variable "force_destroy" {
  description = "Allow terraform destroy to delete the state bucket with every state version in it. Leave false."
  type        = bool
  default     = false
}
