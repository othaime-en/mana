variable "github_config_url" {
  description = "Repository the runners register with, for example https://github.com/owner/mana"
  type        = string

  validation {
    condition     = can(regex("^https://github.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_config_url))
    error_message = "github_config_url must be a repository URL."
  }
}

variable "github_secret_name" {
  description = "Secret in ci-runners with GitHub App credentials, created outside Terraform"
  type        = string
  default     = "mana-runner-github"
}

variable "scale_set_name" {
  description = "Value for runs-on (the repository variable DEPLOY_RUNNER)"
  type        = string
  default     = "mana-deploy"
}

variable "max_runners" {
  description = "Upper bound of concurrent runners"
  type        = number
  default     = 2
}

variable "arc_version" {
  description = "Actions Runner Controller chart version"
  type        = string
  default     = "0.15.1"
}

variable "runner_image" {
  description = "Runner image"
  type        = string
  default     = "ghcr.io/actions/actions-runner:2.339.1"
}
