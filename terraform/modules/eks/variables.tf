variable "cluster_name" {
  description = "Name of the cluster and its VPC"
  type        = string
}

variable "kubernetes_version" {
  description = "EKS Kubernetes minor version, one in standard support"
  type        = string
  default     = "1.36"
}

variable "vpc_cidr" {
  description = "CIDR block of the VPC"
  type        = string
  default     = "10.0.0.0/16"
}

variable "az_count" {
  description = "Availability zones to spread over"
  type        = number
  default     = 2

  validation {
    condition     = var.az_count >= 2 && var.az_count <= 3
    error_message = "az_count must be 2 or 3."
  }
}

variable "single_nat_gateway" {
  description = "One NAT gateway for all zones: cheaper, but a zone outage cuts egress"
  type        = bool
  default     = true
}

variable "api_allowed_cidrs" {
  description = "CIDRs that may reach the public API endpoint; empty keeps it private"
  type        = list(string)

  validation {
    condition     = alltrue([for cidr in var.api_allowed_cidrs : !endswith(cidr, "/0")])
    error_message = "Do not open the API server to the internet; list your own addresses."
  }
}

variable "node_instance_types" {
  description = "Instance types of the node group"
  type        = list(string)
  default     = ["t3.large"]
}

variable "node_count" {
  description = "Size of the node group"
  type = object({
    min     = number
    desired = number
    max     = number
  })
  default = {
    min     = 2
    desired = 2
    max     = 3
  }
}

variable "tags" {
  description = "Tags on every resource"
  type        = map(string)
  default     = {}
}
