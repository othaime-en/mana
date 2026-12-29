# Layer 2 of an AWS environment: what runs on the cluster before the workloads.
# Kept apart from the cluster so the providers never depend on resources that do
# not exist yet.
terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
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

  backend "s3" {
    encrypt      = true
    use_lockfile = true
  }
}

variable "environment" {
  description = "dev or production"
  type        = string

  validation {
    condition     = contains(["dev", "production"], var.environment)
    error_message = "environment must be dev or production."
  }
}

variable "region" {
  description = "AWS region of the cluster"
  type        = string
  default     = "us-east-1"
}

provider "aws" {
  region = var.region
}

data "aws_eks_cluster" "this" {
  name = "mana-${var.environment}"
}

locals {
  cluster_auth = {
    api_version = "client.authentication.k8s.io/v1beta1"
    command     = "aws"
    args        = ["eks", "get-token", "--region", var.region, "--cluster-name", data.aws_eks_cluster.this.name]
  }
  cluster_ca = base64decode(data.aws_eks_cluster.this.certificate_authority[0].data)
}

provider "kubernetes" {
  host                   = data.aws_eks_cluster.this.endpoint
  cluster_ca_certificate = local.cluster_ca

  exec {
    api_version = local.cluster_auth.api_version
    command     = local.cluster_auth.command
    args        = local.cluster_auth.args
  }
}

provider "helm" {
  kubernetes = {
    host                   = data.aws_eks_cluster.this.endpoint
    cluster_ca_certificate = local.cluster_ca
    exec                   = local.cluster_auth
  }
}

# EKS has no default StorageClass, so the Redis and Prometheus claims would stay Pending
resource "kubernetes_storage_class_v1" "gp3" {
  metadata {
    name = "gp3"
    annotations = {
      "storageclass.kubernetes.io/is-default-class" = "true"
    }
  }

  storage_provisioner    = "ebs.csi.aws.com"
  volume_binding_mode    = "WaitForFirstConsumer"
  allow_volume_expansion = true
  reclaim_policy         = "Delete"

  parameters = {
    type      = "gp3"
    encrypted = "true"
  }
}

module "monitoring" {
  source     = "../../modules/monitoring"
  depends_on = [kubernetes_storage_class_v1.gp3]
}

module "gateway" {
  source = "../../modules/gateway"
}

variable "runner_github_url" {
  description = "Repository URL to register in-cluster deploy runners with; null installs none"
  type        = string
  default     = null
}

module "runners" {
  count  = var.runner_github_url == null ? 0 : 1
  source = "../../modules/runners"

  github_config_url = var.runner_github_url
}
