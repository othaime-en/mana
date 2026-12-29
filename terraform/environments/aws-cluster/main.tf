# Layer 1 of an AWS environment: network and cluster. Initialise it through
# scripts/terraform.sh, which picks the state key and the tfvars together.
terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  backend "s3" {
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = var.region
}

module "eks" {
  source = "../../modules/eks"

  cluster_name        = "mana-${var.environment}"
  api_allowed_cidrs   = var.api_allowed_cidrs
  az_count            = var.az_count
  single_nat_gateway  = var.single_nat_gateway
  node_instance_types = var.node_instance_types
  node_count          = var.node_count

  tags = {
    project     = "mana"
    environment = var.environment
    managed-by  = "terraform"
  }
}
