variable "name" {
  type = string
}

variable "log_group_prefix" {
  description = "Prefix for application log groups, for example /fabguard/dev."
  type        = string
}

variable "kms_key_arn" {
  type = string
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "alarm_email" {
  description = "Optional e-mail address subscribed to the alarm topic (must confirm the subscription). Empty means no subscription."
  type        = string
  default     = ""
}

variable "cluster_name" {
  type = string
}

variable "service_names" {
  description = "ECS service names keyed by api, worker and ui."
  type        = map(string)
}

variable "alb_arn_suffix" {
  type = string
}

variable "api_target_group_arn_suffix" {
  type = string
}

variable "ui_exposed" {
  description = "True when the UI target group exists (alb expose_ui). The UI health alarm is created only then."
  type        = bool
  default     = false
}

variable "ui_target_group_arn_suffix" {
  description = "Null unless the UI is exposed."
  type        = string
  default     = null
}

variable "db_instance_identifier" {
  type = string
}

variable "db_allocated_storage_gb" {
  type = number
}

variable "db_max_connections_alarm" {
  description = "Alarm when open connections exceed this. t4g.micro allows roughly 110."
  type        = number
  default     = 80
}

variable "ecs_cpu_threshold_percent" {
  type    = number
  default = 85
}

variable "ecs_memory_threshold_percent" {
  type    = number
  default = 85
}
