variable "name" {
  type = string
}

variable "vpc_id" {
  type = string
}

variable "public_subnet_ids" {
  type = list(string)
}

variable "allowed_cidrs" {
  description = <<-EOT
    Source CIDRs allowed to reach the load balancer. There is no default on purpose: choose your
    own address (for example "203.0.113.7/32"). 0.0.0.0/0 and ::/0 are rejected.
  EOT
  type        = list(string)

  validation {
    condition     = length(var.allowed_cidrs) > 0
    error_message = "allowed_cidrs must contain at least one CIDR."
  }

  validation {
    condition     = alltrue([for c in var.allowed_cidrs : can(cidrhost(c, 0))])
    error_message = "Every allowed_cidrs entry must be a valid CIDR such as 203.0.113.7/32."
  }

  validation {
    condition     = !anytrue([for c in var.allowed_cidrs : contains(["0.0.0.0/0", "::/0"], c)])
    error_message = "The load balancer is not allowed to be open to the whole internet; list specific CIDRs."
  }
}

variable "certificate_arn" {
  description = <<-EOT
    ACM certificate ARN. When set, the load balancer serves HTTPS on 443 (TLS 1.2+ policy) and
    port 80 only redirects. When null (the dev default) it serves plain HTTP on 80, so bearer
    tokens and the Streamlit session travel unencrypted: acceptable only from a trusted CIDR.
  EOT
  type        = string
  default     = null
}

variable "enable_deletion_protection" {
  type    = bool
  default = true
}

variable "api_port" {
  type    = number
  default = 8000
}

variable "ui_port" {
  type    = number
  default = 8501
}

variable "ui_health_path" {
  type    = string
  default = "/_stcore/health"
}
