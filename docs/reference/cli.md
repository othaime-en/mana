# CLI Reference

MANA does not ship a standalone command-line client. Day-to-day operations use four tools that the repository already provides or assumes: **`make`** (shortcuts), **`scripts/deploy.sh`** (end-to-end deployment), **`docker compose`** (local stack) and **`curl`/`kubectl`** (talking to the running system). This page documents each.

!!! warning "Some Makefile targets point at scripts that do not exist yet"

Run `make` or `make help` at any time to list targets with descriptions.

## Makefile

Variables can be overridden per invocation, for example `make deploy-app NAMESPACE=staging APP_VERSION=1.2.3`.

| Variable          | Default                            |
| ----------------- | ---------------------------------- |
| `CLUSTER_NAME`    | `self-healing-cicd`                |
| `NAMESPACE`       | `production`                       |
| `APP_VERSION`     | `<git short sha>-<unix timestamp>` |
| `DOCKER_REGISTRY` | `localhost:5000` (unused)          |

| Target | Does |
| ------ | ---- |
| `make setup` | Creates the Kind cluster and installs Python dependencies |
| `make build`, `make load-images` | Builds the images and loads them into Kind |
| `make test`, `make lint`, `make format` | Tests and linters |
| `make deploy ENV=local` | `scripts/deploy.sh --env $(ENV)` |
| `make deploy-app ENV=local` | The same without Terraform |
| `make manifests ENV=local` | Renders an environment's manifests |
| `make port-forward-*`, `make logs-*` | Access and logs |
| `make dev-start`, `dev-stop`, `dev-logs` | The Docker Compose stack |
| `make docs` | `mkdocs build --strict` |

### Status and utilities

| Target                                      | What it does                                                   |
| ------------------------------------------- | -------------------------------------------------------------- |
| `make status`                               | Cluster info, namespaces and deployments across all namespaces |
| `make pods`, `make services`, `make events` | Cluster-wide pods, services and the last 20 events             |
| `make describe-app`                         | `kubectl describe deployment sample-app`                       |
| `make shell-app`, `make shell-orchestrator` | Open `/bin/sh` in the first matching pod                       |
| `make restart-app`                          | `kubectl rollout restart deployment/sample-app`                |
| `make scale-app REPLICAS=N`                 | Scale the sample app                                           |

### Cleanup

`make clean` deletes the Kind cluster and the local Terraform state.

## `scripts/deploy.sh`

`scripts/deploy.sh --help` lists the options. It applies Terraform for the environment, then its Kustomize overlay, then creates missing secrets and waits for the rollouts. It refuses a `kubectl` context that does not match `--env`, keeps live versions unless an image is named, and needs named images for a first `dev` or `production` deploy.

## Other scripts

| Script | Does |
| ------ | ---- |
| `scripts/terraform.sh <env> <cluster\|platform> <action>` | Terraform for AWS with the matching state key and variables |
| `scripts/validate-manifests.sh [--server]` | Renders and checks every environment |

## Docker Compose

```bash
docker compose up -d                    # redis, sample-app, orchestrator, prometheus, grafana, loki, alloy
docker compose ps
docker compose logs -f orchestrator
docker compose up -d --build sample-app # rebuild one service
docker compose down -v                  # stop and delete volumes
```

## Operating a Running System

Replace `$MANA` with your orchestrator URL (see the [API Reference](api.md)).

### Orchestrator

```bash
# Is it healthy, and are Redis/Kubernetes reachable?
curl -s $MANA/health | jq

# Which settings are active?
curl -s $MANA/config | jq

# What happened to a deployment?
curl -s $MANA/deployment/<deployment-id> | jq
curl -s "$MANA/deployments/recent?namespace=production&limit=20" | jq

# Manual rollback through MANA (audited, verified)
curl -s -X POST $MANA/rollback -H 'Content-Type: application/json' \
  -d '{"namespace":"production","deployment_name":"sample-app","target_version":"<tag>"}'

# Simulate a failure event
curl -s -X POST $MANA/webhook/deployment -H 'Content-Type: application/json' \
  -d '{"deployment_id":"demo-1","namespace":"production","app_name":"sample-app","version":"v2","status":"failed","failure_type":"health_check_failure","metadata":{"workflow_run_id":"1"}}'
```

### Logs and audit trail

```bash
kubectl logs -n orchestrator -l app=orchestrator --tail=200 -f
kubectl logs -n orchestrator -l app=orchestrator | grep "AUDIT:"
kubectl logs -n orchestrator -l app=orchestrator | grep "<deployment-id>"
```

### Redis inspection

```bash
kubectl exec -n orchestrator redis-0 -- redis-cli zrevrange mana:recent 0 9
kubectl exec -n orchestrator redis-0 -- redis-cli get 'last_successful:production:sample-app'
kubectl exec -n orchestrator redis-0 -- redis-cli ttl 'deployment:<deployment-id>'
```

### Sample app

```bash
kubectl get pods -n production -l app=sample-app -w
kubectl rollout history deployment/sample-app -n production
kubectl set env deployment/sample-app FAILURE_RATE=0.5 -n staging
kubectl set image deployment/sample-app sample-app=ghcr.io/<owner>/mana/sample-app:<tag> -n staging
```

### Monitoring

```bash
make port-forward-prometheus   # then open http://localhost:9090/targets
make port-forward-grafana      # http://localhost:3000 (admin; password from the prometheus-grafana secret)
curl -s http://localhost:9090/api/v1/query --data-urlencode 'query=sum(rate(deployments_total[5m])) by (status)' | jq
```

## Exit Codes and Output Conventions

| Tool                                         | Success | Failure                                       |
| -------------------------------------------- | ------- | --------------------------------------------- |
| `scripts/deploy.sh`, `terraform.sh` | `0`     | non-zero with an `Error:` line (`2` for bad usage of `terraform.sh`) |
| `make`                                       | `0`     | `2` (Make's code for a failed recipe)         |
| `curl --fail`                                | `0`     | `22` for HTTP 4xx/5xx                         |

Scripts print `[INFO]`, `[SUCCESS]`, `[WARNING]` and `[ERROR]` prefixes with ANSI colours; pipe through `sed 's/\x1b\[[0-9;]*m//g'` if you need plain text in CI logs.
