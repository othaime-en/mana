output "grafana_port_forward" {
  description = "Command that exposes Grafana on localhost:3000"
  value       = "kubectl -n monitoring port-forward svc/${helm_release.prometheus.name}-grafana 3000:80"
}

output "prometheus_port_forward" {
  description = "Command that exposes Prometheus on localhost:9090"
  value       = "kubectl -n monitoring port-forward svc/${helm_release.prometheus.name}-kube-prometheus-prometheus 9090:9090"
}
