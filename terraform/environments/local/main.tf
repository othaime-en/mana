# Platform charts for a Kind or Minikube cluster. State stays in this directory.
terraform {
  required_version = ">= 1.10.0"

  required_providers {
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 2.38"
    }
    helm = {
      source  = "hashicorp/helm"
      version = "~> 3.3"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }
}

provider "kubernetes" {
  config_path    = var.kubeconfig_path
  config_context = var.kube_context
}

provider "helm" {
  kubernetes = {
    config_path    = var.kubeconfig_path
    config_context = var.kube_context
  }
}

# Workloads, namespaces, RBAC and network policies are Kustomize manifests
# (kubernetes/overlays); Terraform owns infrastructure and platform charts only.
module "monitoring" {
  count  = var.enable_monitoring ? 1 : 0
  source = "../../modules/monitoring"

  prometheus_memory_request = "512Mi"
  prometheus_memory_limit   = "1Gi"
}

module "gateway" {
  source = "../../modules/gateway"
}

module "runners" {
  count  = var.runner_github_url == null ? 0 : 1
  source = "../../modules/runners"

  github_config_url = var.runner_github_url
}
