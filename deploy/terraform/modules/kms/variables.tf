variable "name" {
  description = "Key alias suffix, for example fabguard-dev."
  type        = string
}

variable "account_id" {
  type = string
}

variable "partition" {
  type = string
}

variable "region" {
  type = string
}

variable "deletion_window_in_days" {
  description = "Waiting period before a scheduled key deletion takes effect (7 to 30)."
  type        = number
  default     = 7
}
