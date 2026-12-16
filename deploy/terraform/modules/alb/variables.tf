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
    own address (for example "203.0.113.7/32"). A range wider than /8 (IPv4) or /32 (IPv6) is
    rejected, which covers 0.0.0.0/0 and ::/0 and also the two /1 halves that add up to them. The check
    is on the prefix length only: a /8 is still 16 million addresses, so use the narrowest range
    that covers the people who need access.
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

  # A literal match on 0.0.0.0/0 and ::/0 is bypassed by 0.0.0.0/1 plus 128.0.0.0/1, so the check is
  # on the prefix length: nothing wider than a /8 (IPv4) or a /32 (IPv6).
  validation {
    condition = alltrue([
      for c in var.allowed_cidrs :
      try(tonumber(split("/", c)[1]), 0) >= (strcontains(c, ":") ? 32 : 8)
    ])
    error_message = "allowed_cidrs entries must be /8 or narrower for IPv4 and /32 or narrower for IPv6, so the load balancer cannot be opened to the whole internet (0.0.0.0/0, ::/0 or two /1 halves); list specific CIDRs."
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

variable "expose_ui" {
  description = <<-EOT
    Publish the Streamlit operator UI behind the load balancer. It has no authentication of its own,
    so this needs certificate_arn and ui_oidc (an OIDC login in front of it). Default false: the
    load balancer then routes only /v1/*, /livez, /readyz and /health to the API and answers 404 for
    everything else.
  EOT
  type        = bool
  default     = false
}

variable "ui_oidc" {
  description = "OIDC identity provider settings for the authenticate-oidc action in front of the UI. Required when expose_ui is true."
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
