variable "kube_prometheus_stack_version" {
  description = "Chart version of kube-prometheus-stack"
  type        = string
  default     = "96.11.1"
}

variable "prometheus_memory_request" {
  description = "Prometheus memory request"
  type        = string
  default     = "2Gi"
}

variable "prometheus_memory_limit" {
  description = "Prometheus memory limit"
  type        = string
  default     = "4Gi"
}
