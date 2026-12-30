#!/usr/bin/env bash
# Deploy Mana to one environment: platform (Terraform), then workloads (Kustomize).
# Re-running it never changes which version is live unless you name an image, so
# it cannot undo a rollback.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCAL_APP_IMAGE="sample-app:1.0.0"
LOCAL_ORCHESTRATOR_IMAGE="orchestrator:latest"

usage() {
  cat <<'USAGE'
Usage: scripts/deploy.sh [--env local|dev|production] [options]

  --env NAME                Environment (default: local)
  --app-image REF           Sample app image to run (default: keep the live one)
  --orchestrator-image REF  Orchestrator image to run (default: keep the live one)
  --skip-platform           Do not run Terraform
  --skip-monitoring         Local only: platform without the monitoring stack
  --skip-build              Local only: do not build or load images
  --no-wait                 Do not wait for the rollouts
  --any-context             Do not check that the kubectl context matches --env
  -h, --help                Show this help

dev and production need TF_STATE_BUCKET (see scripts/terraform.sh), an existing
cluster (terraform layer "cluster") and images in a registry; pin them by digest,
for example --app-image ghcr.io/owner/mana/sample-app:v1a2b3c4@sha256:...
USAGE
}

die() { echo "Error: $*" >&2; exit 1; }
log() { echo "==> $*"; }

environment=local app_image="" orchestrator_image=""
platform=true monitoring=true build=true wait_rollout=true check_context=true

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h | --help) usage; exit 0 ;;
    --env) [[ $# -ge 2 ]] || die "--env needs a value"; environment=$2; shift 2 ;;
    --app-image) [[ $# -ge 2 ]] || die "--app-image needs a value"; app_image=$2; shift 2 ;;
    --orchestrator-image) [[ $# -ge 2 ]] || die "--orchestrator-image needs a value"; orchestrator_image=$2; shift 2 ;;
    --skip-platform) platform=false; shift ;;
    --skip-monitoring) monitoring=false; shift ;;
    --skip-build) build=false; shift ;;
    --no-wait) wait_rollout=false; shift ;;
    --any-context) check_context=false; shift ;;
    *) usage >&2; die "unknown option: $1" ;;
  esac
done

[[ $environment =~ ^(local|dev|production)$ ]] || die "--env must be local, dev or production"
image_pattern='^[A-Za-z0-9][A-Za-z0-9._/:@-]*$'
for image in "$app_image" "$orchestrator_image"; do
  [[ -z $image || $image =~ $image_pattern ]] || die "invalid image reference: $image"
done
command -v kubectl >/dev/null || die "kubectl is required"

context=$(kubectl config current-context 2>/dev/null) || die "kubectl has no current context"
if $check_context; then
  case $environment in
    local) [[ $context == kind-* || $context == minikube ]] || die "context $context is not a local cluster" ;;
    *) [[ $context == *"mana-$environment" ]] || die "context $context is not the mana-$environment cluster" ;;
  esac
fi

if [[ $environment == local ]] && $build; then
  command -v docker >/dev/null || die "docker is required to build images (or use --skip-build)"
  log "Building images"
  docker build -t "$LOCAL_APP_IMAGE" "$ROOT/sample-app"
  docker build -t "$LOCAL_ORCHESTRATOR_IMAGE" "$ROOT/orchestrator"
  if [[ $context == kind-* ]]; then
    kind load docker-image "$LOCAL_APP_IMAGE" "$LOCAL_ORCHESTRATOR_IMAGE" --name "${context#kind-}"
  elif [[ $context == minikube ]]; then
    minikube image load "$LOCAL_APP_IMAGE"
    minikube image load "$LOCAL_ORCHESTRATOR_IMAGE"
  fi
fi

if $platform; then
  log "Applying the platform with Terraform"
  if [[ $environment == local ]]; then
    terraform="${TERRAFORM:-terraform}"
    dir="$ROOT/terraform/environments/local"
    "$terraform" -chdir="$dir" init -input=false
    "$terraform" -chdir="$dir" apply -var="kube_context=$context" -var="enable_monitoring=$monitoring"
  else
    "$ROOT/scripts/terraform.sh" "$environment" platform apply
  fi
fi

render_dir=$(mktemp -d "$ROOT/kubernetes/.render-XXXXXX")
trap 'rm -rf "$render_dir"' EXIT

live() { # namespace deployment jsonpath
  kubectl -n "$1" get deployment "$2" -o "jsonpath=$3" 2>/dev/null || true
}

patches=""
pin() { # namespace deployment requested-image
  local namespace=$1 name=$2 image=$3 version=""
  if [[ -z $image ]]; then
    image=$(live "$namespace" "$name" "{.spec.template.spec.containers[?(@.name==\"$name\")].image}")
    if [[ -z $image ]]; then
      [[ $environment == local ]] && return 0
      # A mutable fallback tag could never serve as a rollback target
      die "first deploy of $namespace/$name: pass --app-image and --orchestrator-image"
    fi
    version=$(live "$namespace" "$name" '{.spec.template.metadata.labels.version}')
    log "Keeping $namespace/$name on $image"
  else
    local tag=${image%@*}
    tag=${tag##*/}
    [[ $tag != *:* ]] || version=${tag##*:}
  fi
  patches+="  - target: {kind: Deployment, name: $name, namespace: $namespace}
    patch: |-
      - {op: replace, path: /spec/template/spec/containers/0/image, value: \"$image\"}
"
  if [[ -n $version ]]; then
    patches+="      - {op: add, path: /metadata/labels/version, value: \"$version\"}
      - {op: add, path: /spec/template/metadata/labels/version, value: \"$version\"}
"
  fi
}

pin production sample-app "$app_image"
pin staging sample-app "$app_image"
pin orchestrator orchestrator "$orchestrator_image"

{
  printf 'apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n  - ../overlays/%s\n' "$environment"
  [[ -z $patches ]] || printf 'patches:\n%s' "$patches"
} >"$render_dir/kustomization.yaml"

log "Applying kubernetes/overlays/$environment"
kubectl kustomize "$render_dir" >"$render_dir/rendered.yaml"
kubectl apply -f "$render_dir/rendered.yaml"

"$ROOT/scripts/create-secrets.sh"

if $wait_rollout; then
  log "Waiting for the rollouts"
  kubectl -n orchestrator rollout status statefulset/redis --timeout=300s
  kubectl -n orchestrator rollout status deployment/orchestrator --timeout=300s
  kubectl -n production rollout status deployment/sample-app --timeout=300s
  kubectl -n staging rollout status deployment/sample-app --timeout=300s
fi

log "Done. Orchestrator: kubectl -n orchestrator port-forward svc/orchestrator-service 8000:8000"
