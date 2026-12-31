resource "random_password" "grafana_admin" {
  length  = 32
  special = false
}

# Prometheus
resource "helm_release" "prometheus" {
  name             = "prometheus"
  repository       = "https://prometheus-community.github.io/helm-charts"
  chart            = "kube-prometheus-stack"
  namespace        = "monitoring"
  create_namespace = true
  version          = var.kube_prometheus_stack_version

  values = [
    file("${path.module}/values/prometheus-values.yaml"),
    yamlencode({
      prometheus = {
        prometheusSpec = {
          resources = {
            requests = { cpu = "250m", memory = var.prometheus_memory_request }
            limits   = { cpu = "1000m", memory = var.prometheus_memory_limit }
          }
        }
        additionalServiceMonitors = local.service_monitors
      }
      additionalPrometheusRulesMap = {
        mana = { groups = local.rule_groups }
      }
    }),
  ]

  set = [
    {
      name  = "prometheus.prometheusSpec.retention"
      value = "7d"
    },
    {
      name  = "prometheus.prometheusSpec.storageSpec.volumeClaimTemplate.spec.resources.requests.storage"
      value = "10Gi"
    },
  ]

  set_sensitive = [
    {
      name  = "grafana.adminPassword"
      value = random_password.grafana_admin.result
    },
  ]
}

# Loki for log aggregation
resource "helm_release" "loki" {
  name       = "loki"
  repository = "https://grafana.github.io/helm-charts"
  chart      = "loki-stack"
  namespace  = "monitoring"
  version    = "2.9.11"
  depends_on = [helm_release.prometheus]

  set = [
    {
      name  = "loki.enabled"
      value = "true"
    },
    {
      name  = "promtail.enabled"
      value = "false" # Promtail is end-of-life; Alloy ships the logs
    },
    {
      name  = "grafana.enabled"
      value = "false" # Using Grafana from prometheus stack
    },
  ]
}

# Alloy ships pod logs and cluster events to Loki. loki.source.kubernetes reads
# logs through the API server, so a single replica is right: a DaemonSet would
# send every pod's logs once per node.
resource "helm_release" "alloy" {
  name       = "alloy"
  repository = "https://grafana.github.io/helm-charts"
  chart      = "alloy"
  namespace  = "monitoring"
  version    = "1.13.1"

  values = [yamlencode({
    image = {
      tag = "v1.21.2"
    }
    controller = {
      type     = "deployment"
      replicas = 1
    }
    alloy = {
      configMap = {
        content = file("${local.monitoring_dir}/alloy/config.alloy")
      }
      extraEnv = [{
        name  = "LOKI_URL"
        value = "http://loki.monitoring.svc.cluster.local:3100/loki/api/v1/push"
      }]
    }
    rbac = {
      rules = [{
        apiGroups = [""]
        resources = ["pods", "pods/log", "namespaces", "events"]
        verbs     = ["get", "list", "watch"]
      }]
    }
  })]

  depends_on = [helm_release.loki]
}

# Rules and dashboards come from monitoring/, the same files Compose mounts
locals {
  monitoring_dir = "${path.module}/../../../monitoring"
  rule_files     = ["alerts.yml", "recording-rules.yml"]
  rule_groups = flatten([
    for file in local.rule_files :
    yamldecode(file("${local.monitoring_dir}/prometheus/${file}")).groups
  ])
  dashboard_files = fileset("${local.monitoring_dir}/grafana/dashboards", "*.json")

  # jobLabel makes the job label "sample-app" or "orchestrator", which the alerts select
  service_monitors = [
    for app, namespaces in {
      "sample-app"   = ["production", "staging"]
      "orchestrator" = ["orchestrator"]
    } :
    {
      name              = "mana-${app}"
      jobLabel          = "app"
      selector          = { matchLabels = { app = app } }
      namespaceSelector = { matchNames = namespaces }
      endpoints         = [{ port = "http", path = "/metrics", interval = "15s" }]
    }
  ]
}

resource "kubernetes_config_map" "grafana_dashboards" {
  for_each   = local.dashboard_files
  depends_on = [helm_release.prometheus]

  metadata {
    name      = "mana-dashboard-${trimsuffix(each.value, ".json")}"
    namespace = "monitoring"
    labels = {
      grafana_dashboard = "1"
    }
  }

  data = {
    (each.value) = file("${local.monitoring_dir}/grafana/dashboards/${each.value}")
  }
}
