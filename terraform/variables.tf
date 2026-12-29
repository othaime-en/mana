variable "environment" {
  description = "Environment name (local, dev, staging, production)"
  type        = string
  default     = "production"

  validation {
    condition     = contains(["local", "dev", "staging", "production"], var.environment)
    error_message = "Environment must be one of: local, dev, staging, production."
  }
}

variable "enable_monitoring" {
  description = "Deploy the Prometheus/Grafana/Loki monitoring stack"
  type        = bool
  default     = true
}
