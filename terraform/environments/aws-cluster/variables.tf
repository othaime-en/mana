variable "environment" {
  description = "dev or production"
  type        = string

  validation {
    condition     = contains(["dev", "production"], var.environment)
    error_message = "environment must be dev or production."
  }
}

variable "region" {
  description = "AWS region"
  type        = string
  default     = "us-east-1"
}

variable "api_allowed_cidrs" {
  description = "Addresses that may reach the API server, for example [\"203.0.113.7/32\"]"
  type        = list(string)

  validation {
    condition     = alltrue([for cidr in var.api_allowed_cidrs : can(cidrhost(cidr, 0)) && !endswith(cidr, "/0")])
    error_message = "List your own addresses in CIDR notation; the API server is never opened to the internet."
  }
}

variable "az_count" {
  description = "Availability zones"
  type        = number
}

variable "single_nat_gateway" {
  description = "Share one NAT gateway"
  type        = bool
}

variable "node_instance_types" {
  description = "Node instance types"
  type        = list(string)
}

variable "node_count" {
  description = "Node group size"
  type = object({
    min     = number
    desired = number
    max     = number
  })
}
