#!/usr/bin/env bash
# Run Terraform for one AWS environment with the matching state key and tfvars.
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: scripts/terraform.sh <dev|production> <cluster|platform> <plan|apply|destroy|output> [args...]

Environment:
  TF_STATE_BUCKET  S3 bucket made by terraform/bootstrap (required)
  AWS_REGION       region of the bucket and the cluster (default us-east-1)
  TERRAFORM        terraform binary to use (default terraform)

Set TF_VAR_api_allowed_cidrs='["203.0.113.7/32"]' for the cluster layer.
USAGE
}

case "${1:-}" in -h | --help) usage; exit 0 ;; esac
[[ $# -ge 3 ]] || { usage >&2; exit 2; }

environment=$1 layer=$2 action=$3
shift 3
[[ $environment =~ ^(dev|production)$ ]] || { echo "unknown environment: $environment" >&2; exit 2; }
[[ $layer =~ ^(cluster|platform)$ ]] || { echo "unknown layer: $layer" >&2; exit 2; }
[[ $action =~ ^(plan|apply|destroy|output)$ ]] || { echo "unknown action: $action" >&2; exit 2; }
: "${TF_STATE_BUCKET:?set TF_STATE_BUCKET to the bucket made by terraform/bootstrap}"

region=${AWS_REGION:-us-east-1}
terraform=${TERRAFORM:-terraform}
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/terraform/environments/aws-$layer"

# -reconfigure: the directory is shared between environments, so never carry a backend over
"$terraform" -chdir="$root" init -reconfigure -input=false \
  -backend-config="bucket=$TF_STATE_BUCKET" \
  -backend-config="key=mana/$environment/$layer.tfstate" \
  -backend-config="region=$region"

var_args=()
if [[ $action != output ]]; then
  var_args=(-var-file="$environment.tfvars" -var="region=$region")
fi
"$terraform" -chdir="$root" "$action" "${var_args[@]}" "$@"
