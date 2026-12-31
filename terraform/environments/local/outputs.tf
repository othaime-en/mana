output "grafana_port_forward" {
  description = "Command that exposes Grafana on localhost:3000"
  value       = var.enable_monitoring ? module.monitoring[0].grafana_port_forward : null
}

output "prometheus_port_forward" {
  description = "Command that exposes Prometheus on localhost:9090"
  value       = var.enable_monitoring ? module.monitoring[0].prometheus_port_forward : null
}
