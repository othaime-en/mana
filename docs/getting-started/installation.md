# Installation

MANA is installed from the Kubernetes manifests in `orchestrator/k8s/` or with the Terraform modules in `terraform/`. There is no Helm chart for MANA itself (Helm is used only to install the monitoring stack and, in `scripts/deploy.sh`, an optional Redis).

For a guided local walkthrough see the [Quick Start](quick-start.md).

## What Gets Installed

| Resource                                                                                                     | Namespace      | Source                             |
| ------------------------------------------------------------------------------------------------------------ | -------------- | ---------------------------------- |
| Namespace `orchestrator`                                                                                     |                | `orchestrator/k8s/deployment.yaml` |
| Deployment `orchestrator` (2 replicas) and Service `orchestrator-service` (8000)                             | `orchestrator` | `orchestrator/k8s/deployment.yaml` |
| ServiceAccount `orchestrator-sa` | `orchestrator` | `orchestrator/k8s/deployment.yaml` |
| ConfigMap `mana-policy` (the [recovery policy](../configuration/recovery-policy.md), mounted at `/etc/mana/policy.yaml`) | `orchestrator` | `orchestrator/k8s/policy-configmap.yaml` |
| Role and RoleBinding `mana-orchestrator` | `production`, `staging`, `canary` | `orchestrator/k8s/rbac.yaml` |
| Deployment `redis` (1 replica) and Service `redis-service` (6379)                                            | `orchestrator` | `orchestrator/k8s/redis.yaml`      |
| Secret `orchestrator-secrets` (`redis-password`, `webhook-secret`, `api-key`)                                | `orchestrator` | `scripts/create-secrets.sh`        |
| Secret `github-token`                                                                                        | `orchestrator` | **you create it**                  |

## Prerequisites

- A Kubernetes cluster, v1.23+, and `kubectl` access with rights to create namespaces and cluster-scoped RBAC
- Docker, to build the orchestrator image (or a registry that already hosts it)
- A GitHub token, if you want automatic retries (see [Orchestrator Configuration](../configuration/orchestrator.md#github-integration))

## Method 1: Manual Manifests

### 1. Get the orchestrator image into the cluster

The manifest uses `image: orchestrator:latest` with `imagePullPolicy: IfNotPresent`, so the image must exist on the nodes or be pullable under that name.

=== "Kind"

    ```bash
    docker build -t orchestrator:latest orchestrator/
    kind load docker-image orchestrator:latest --name <cluster-name>
    ```

=== "Minikube"

    ```bash
    docker build -t orchestrator:latest orchestrator/
    minikube image load orchestrator:latest
    ```

=== "Registry (EKS, GKE, AKS, shared clusters)"

    ```bash
    docker build -t <registry>/orchestrator:<tag> orchestrator/
    docker push <registry>/orchestrator:<tag>
    # then edit orchestrator/k8s/deployment.yaml: image: <registry>/orchestrator:<tag>
    ```

    The CI workflow also publishes `ghcr.io/<owner>/<repo>/orchestrator:<version>` and `:latest` on pushes. GHCR packages are private by default, so either make the package public or add an `imagePullSecret` to the ServiceAccount or pod spec.

### 2. Deploy

```bash
# edit GITHUB_REPO in orchestrator/k8s/deployment.yaml to match
scripts/deploy.sh --env local
```

See [Environments and Delivery](environments.md) for AWS, redeploying and the upgrade notes. To enable retries, create the GitHub token secret; without it the orchestrator starts and rollbacks still work:

```bash
kubectl -n orchestrator create secret generic github-token --from-literal=token="$GITHUB_TOKEN"
kubectl -n orchestrator rollout restart deployment/orchestrator
```

## Using an External Redis

Point the orchestrator at your own Redis by changing `REDIS_HOST` and `REDIS_PORT`, and skip `redis.yaml`. The client has no password or TLS support yet, so use a network-isolated instance. The bundled Redis uses an `emptyDir`, so state is lost if its pod is rescheduled; that is acceptable for testing because deployment records expire after 24 hours anyway, but it also loses the `last_successful:*` rollback targets.

## Post-Installation Checks

```bash
# Pods and services
kubectl -n orchestrator get pods,svc

# API health (Redis + Kubernetes + GitHub integration flag)
kubectl -n orchestrator port-forward svc/orchestrator-service 8000:8000 &
curl -s localhost:8000/health | jq

# Effective configuration
curl -s localhost:8000/config | jq

# RBAC: can the orchestrator patch Deployments in your app namespace?
kubectl auth can-i patch deployments -n production \
  --as=system:serviceaccount:orchestrator:orchestrator-sa
```

Then:

1. Make sure your applications follow the [conventions](index.md#conventions-for-target-applications).
2. Set up [CI/CD integration](../usage/cicd-integration.md) so the pipeline sends webhooks.
3. Copy the webhook secret into the `MANA_WEBHOOK_SECRET` repository secret and apply the NetworkPolicies after testing them; see [Security](../about/security.md).

## Upgrading

```bash
git pull
scripts/deploy.sh --env local                       # keeps the live versions
kubectl -n orchestrator rollout restart deployment/orchestrator
```

Settings are read only at startup. Deployment records in Redis expire after 24 hours, and `last_successful:*` keys persist on the Redis volume.

## Uninstalling

`make clean` deletes the local Kind cluster. On AWS follow the destroy order in [Environments and Delivery](environments.md#aws).

## Troubleshooting Installation

| Symptom                                                                                      | Cause                                     | Fix                                                                                         |
| -------------------------------------------------------------------------------------------- | ----------------------------------------- | ------------------------------------------------------------------------------------------- |
| `ImagePullBackOff` / `ErrImagePull`                                                          | `orchestrator:latest` is not on the nodes | Load the image (Kind/Minikube) or push to a registry and edit the image name                |
| `CreateContainerConfigError`                                                                 | Secret `github-token` or `orchestrator-secrets` missing | `kubectl create secret generic github-token ... -n orchestrator`; `scripts/create-secrets.sh` |
| `CrashLoopBackOff`, logs show `Cannot connect to Redis`                                      | Redis not running or wrong `REDIS_HOST`   | `kubectl get pods -n orchestrator -l app=redis`; host must be `redis-service` in-cluster    |
| `CrashLoopBackOff`, logs show a `ValueError` such as `max_backoff must be > initial_backoff` | Invalid configuration                     | Fix the value (see [validation errors](../configuration/orchestrator.md#validation-errors)) |
| Pods `Running` but not Ready for about a minute                                              | Probes have a 60 s initial delay          | Wait                                                                                        |
| `/health` returns `degraded`                                                                 | Redis or the Kubernetes API unreachable   | Check Redis pod, ServiceAccount and NetworkPolicies                                         |
| `kubectl auth can-i` returns `no`                                                            | Role or binding not applied in that namespace | `kubectl apply -f orchestrator/k8s/rbac.yaml` (the namespace must exist)                |

Useful commands:

```bash
kubectl -n orchestrator logs -l app=orchestrator --tail=100
kubectl -n orchestrator describe pod -l app=orchestrator
kubectl -n orchestrator get events --sort-by=.metadata.creationTimestamp
```

More in the [Troubleshooting Guide](../usage/troubleshooting.md).
