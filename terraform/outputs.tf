output "grafana_url" {
  description = "Grafana URL after port-forwarding"
  value       = var.enable_monitoring ? module.monitoring.grafana_url : null
}

output "prometheus_url" {
  description = "Prometheus URL after port-forwarding"
  value       = var.enable_monitoring ? module.monitoring.prometheus_url : null
}
