#!/usr/bin/env bash
# Render every environment, check the schemas, and optionally let a real API
# server run admission on them.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GATEWAY_API_VERSION="1.6.1"
GATEWAY_API_SHA256="24d931f22abd8e40c973264319ead7cfa09d0fb7716b7ab1ee2ff174cb063a73"

usage() {
  cat <<'USAGE'
Usage: scripts/validate-manifests.sh [--server]

Render kubernetes/overlays/{local,dev,production} and validate them with
kubeconform. With --server, also install the Gateway API CRDs and namespaces in
the cluster of the current context (a disposable kind cluster) and run a server
side dry run of every environment.

Needs kustomize, kubeconform and, with --server, kubectl and curl.
USAGE
}

server=false
case "${1:-}" in
  "") ;;
  --server) server=true ;;
  -h | --help) usage; exit 0 ;;
  *) usage >&2; exit 2 ;;
esac

for tool in kustomize kubeconform; do
  command -v "$tool" >/dev/null || { echo "Error: $tool is required" >&2; exit 1; }
done

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

for environment in local dev production; do
  kustomize build "$ROOT/kubernetes/overlays/$environment" >"$work/$environment.yaml"
  # Gateway API kinds have no bundled schema; the server dry run checks them
  kubeconform -strict -summary -kubernetes-version 1.36.0 \
    -skip GatewayClass,Gateway,HTTPRoute "$work/$environment.yaml"
done

$server || exit 0

context=$(kubectl config current-context)
[[ $context == kind-* || ${MANA_ALLOW_ANY_CONTEXT:-} == 1 ]] \
  || { echo "Error: --server writes to the cluster; $context is not a kind cluster" >&2; exit 1; }

curl --fail --silent --show-error --location --retry 3 --max-time 60 --output "$work/gateway-api.yaml" \
  "https://github.com/kubernetes-sigs/gateway-api/releases/download/v${GATEWAY_API_VERSION}/standard-install.yaml"
echo "${GATEWAY_API_SHA256}  $work/gateway-api.yaml" | sha256sum --check --status \
  || { echo "Error: checksum mismatch for the Gateway API CRDs" >&2; exit 1; }
kubectl apply --server-side -f "$work/gateway-api.yaml" >/dev/null
kubectl wait --for=condition=established --timeout=60s crd/gateways.gateway.networking.k8s.io \
  crd/gatewayclasses.gateway.networking.k8s.io crd/httproutes.gateway.networking.k8s.io >/dev/null

for namespace in production staging canary orchestrator ci-deployer envoy-gateway-system; do
  kubectl create namespace "$namespace" --dry-run=client -o yaml | kubectl apply --server-side -f - >/dev/null
done

for environment in local dev production; do
  echo "server dry run: $environment"
  kubectl apply --server-side --force-conflicts --dry-run=server -f "$work/$environment.yaml" >/dev/null
done
