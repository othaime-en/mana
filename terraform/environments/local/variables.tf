variable "kubeconfig_path" {
  description = "Kubeconfig of the local cluster"
  type        = string
  default     = "~/.kube/config"
}

variable "kube_context" {
  description = "Context to use; null means the current context"
  type        = string
  default     = null
}

variable "enable_monitoring" {
  description = "Deploy the Prometheus, Grafana, Loki and Alloy stack"
  type        = bool
  default     = true
}
