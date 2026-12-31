# Development Setup

How to get a working development environment for MANA, run the tests, and exercise the system at three levels of fidelity: unit tests with mocks, a Docker Compose stack, and a local Kubernetes cluster.

## Prerequisites

| Tool             | Version    | Needed for                  |
| ---------------- | ---------- | --------------------------- |
| Python           | 3.12+      | Orchestrator and sample app |
| Git              | any recent | Source control              |
| Docker           | 24+        | Images, Compose stack, Kind |
| kubectl          | 1.28+      | Cluster interaction         |
| Kind or Minikube | recent     | Local Kubernetes            |
| Terraform        | 1.5+       | Infrastructure modules      |
| Helm             | 3.x        | the monitoring stack, through Terraform |
| make             | any        | Shortcuts                   |
| jq, curl         | any        | Examples and scripts        |

You only need Python and Git for unit-test work.

## 1. Clone and Install

```bash
git clone https://github.com/othaime-en/mana.git
cd mana

python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
```

One virtual environment serves both components. `requirements-dev.txt` at the repository root includes `orchestrator/requirements-dev.txt` (runtime packages plus `pytest`, `pytest-cov`, `pytest-asyncio` and `httpx`) and `sample-app/requirements-dev.txt` (the sample app's runtime packages plus `pytest` and `pytest-cov`). The two files must pin shared packages to the same version, and `orchestrator/tests/test_requirements_alignment.py` fails if they drift apart. When you bump a shared package such as `pytest`, change it in both files. CI and the Docker images still install each component's own file, so each runs with exactly its own dependencies.

Optional linters used by `make lint`: `pip install flake8 black isort pylint`.

## 2. Run the Tests

Tests mock Redis, Kubernetes and GitHub, so no cluster is needed.

```bash
make test                                   # both suites
cd sample-app   && pytest tests/ -v --cov=src --cov-report=term-missing
cd orchestrator && pytest tests/ -v --cov=src --cov-report=term-missing
```

Current baseline (at the time of writing):

| Suite          | Result     | Coverage | CI gate |
| -------------- | ---------- | -------- | ------- |
| `sample-app`   | 46 passed  | 93%      | 80%     |
| `orchestrator` | 359 passed | 83%      | 75%     |

CI runs both suites on every push and pull request, and fails when coverage drops below the gate. Raise the gate in `.github/workflows/build-and-test.yml` as coverage improves (the orchestrator target is 85%).

!!! note "Test isolation"
`orchestrator/src/api.py` creates the orchestrator at import time, which connects to Redis and loads a kubeconfig. Tests that import it must patch `redis.Redis` and the `kubernetes.config`/`client` calls (the `api` fixture in `orchestrator/tests/conftest.py` does this), or construct `SelfHealingOrchestrator(use_config=False)`.

### Validate monitoring configuration and workflows

CI runs `promtool`, `amtool`, `alloy validate` and `actionlint` (workflow `validate-monitoring.yml`) when files under `monitoring/` or `.github/workflows/` change. To run the same checks locally on Linux amd64:

```bash
scripts/install-validators.sh            # installs into ./.tools/bin, verifies SHA-256 checksums
export PATH="$PWD/.tools/bin:$PATH"
promtool check rules monitoring/prometheus/alerts.yml monitoring/prometheus/recording-rules.yml
promtool check config --syntax-only monitoring/prometheus/prometheus.yml
amtool check-config monitoring/alertmanager/alertmanager.yml
actionlint
for f in monitoring/alloy/*.alloy; do LOKI_URL=http://loki:3100/loki/api/v1/push alloy validate "$f"; done
```

Install `shellcheck` too (`sudo apt-get install shellcheck` or `brew install shellcheck`). `actionlint` runs it on every `run:` script and skips those checks when it is missing, so without it a local pass can hide findings that fail CI, where GitHub's runners have it installed.

`--syntax-only` is needed because `prometheus.yml` points at in-cluster credential files that do not exist on a laptop.

## 3. Run Services Locally Without Containers

### Orchestrator

You need a Redis and a kubeconfig that points at any cluster (Kind is fine).

```bash
docker run -d --name mana-redis -p 6379:6379 redis:8-alpine
cd orchestrator
cp .env.example .env              # set GITHUB_TOKEN/GITHUB_REPO only if you want retries
set -a; source .env; set +a
uvicorn src.api:app --reload --port 8000
```

Open <http://localhost:8000/docs> for the interactive API. The orchestrator exits at startup if Redis or Kubernetes is unreachable.

### Sample app

```bash
cd sample-app
FAILURE_RATE=0.1 ENVIRONMENT=development python -m flask --app src.app run --port 5000
curl localhost:5000/health
```

## 4. Docker Compose Stack

```bash
scripts/create-secrets.sh --compose   # once: writes .env with random MANA_* and Grafana values
make dev-start        # docker compose up -d
make dev-logs
make dev-stop
```

This starts Redis, the sample app, the orchestrator, Prometheus, Grafana (<http://localhost:3000>, user `admin`, password `GRAFANA_ADMIN_PASSWORD` from `.env`), Loki and Alloy.

!!! warning "Known Compose issues to be aware of" - The orchestrator service mounts `~/.kube/config` to `/root/.kube/config`, but the image runs as the non-root user `orchestrator`, which cannot read `/root`. Mount the file to `/home/orchestrator/.kube/config` instead. - A kubeconfig for Kind or Minikube points at `127.0.0.1`, which inside the container is the container itself. Use a kubeconfig whose server address is reachable from Docker (for Kind: `kind get kubeconfig --internal` with the Kind network attached). - The orchestrator service's healthcheck uses `curl`, which the orchestrator image does not install, so Compose reports it unhealthy. Use `python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')"` or add `curl` to the image. - Prometheus in Compose expects an Alertmanager at `alertmanager:9093`, which Compose does not define; alert delivery will not work locally.

## 5. Local Kubernetes

```bash
kind create cluster --name self-healing-cicd        # or: minikube start
make build                                          # sample-app:<tag>, orchestrator:latest
make load-images                                    # kind/minikube image load
kubectl create namespace production
kubectl create namespace orchestrator
kubectl create secret generic github-token --from-literal=token=dummy -n orchestrator
scripts/deploy.sh --env local
```

Notes:

- `make setup` and `make setup-cluster` call scripts that are not in the repository yet; use the commands above.
- `scripts/deploy.sh` needs Terraform; see [Environments and Delivery](../getting-started/environments.md).

### Try the self-healing loop

With `ORCHESTRATOR_URL`, `MANA_WEBHOOK_SECRET` and `MANA_API_KEY` exported as in the [Quick Start](../getting-started/quick-start.md#3-check-that-it-works):

```bash
MANA_DEPLOYMENT_ID=d1 MANA_NAMESPACE=production MANA_VERSION=1.0.0 MANA_STATUS=success scripts/notify-orchestrator.sh
MANA_DEPLOYMENT_ID=d2 MANA_NAMESPACE=production MANA_VERSION=1.1.0 MANA_STATUS=failed \
  MANA_FAILURE_TYPE=health_check_failure scripts/notify-orchestrator.sh
curl -s -H "X-API-Key: $MANA_API_KEY" $ORCHESTRATOR_URL/deployment/d2 | jq
```

`d2` is rolled back only if `1.1.0` is the image tag that is live; otherwise the answer is `skip`.

## 6. Terraform

```bash
terraform fmt -check -recursive terraform
terraform -chdir=terraform/environments/local init -backend=false
terraform -chdir=terraform/environments/local validate
scripts/validate-manifests.sh      # needs kustomize and kubeconform
```

Never commit state: it can contain secrets.

## 7. Documentation

The docs are MkDocs with the `shadcn` theme and live in `docs/`; navigation is in `mkdocs.yml`.

```bash
pip install mkdocs mkdocs-shadcn pymdown-extensions
mkdocs serve                 # live preview at http://127.0.0.1:8000
mkdocs build --strict        # fails on broken links and nav errors
```

Admonitions (`!!! note`), tabs (`=== "Title"`), task lists and `mermaid` fences are enabled. Draw diagrams as SVG files in `docs/assets/diagrams/` and embed them with a normal image link (for example `![Alt text](../assets/diagrams/component-map.svg)`) instead of ASCII art.

## Project Layout

```text
orchestrator/   FastAPI service (src/, tests/, k8s/, Dockerfile)
sample-app/     Flask target app (src/, tests/, k8s/, Dockerfile)
terraform/      environments/, modules/ (eks, gateway, monitoring, runners), bootstrap/
kubernetes/     Standalone security manifests
monitoring/     Prometheus, Grafana, Loki, Alloy, Alertmanager configs
kubernetes/     overlays/, apps/, security/, gateway/
scripts/        deploy.sh, terraform.sh, validate-manifests.sh
.github/        Workflows
docs/           This documentation
```

## Editor and Quality Settings

- Format Python with `black` and sort imports with `isort` (`make format`). CI runs `flake8 --max-line-length=100 --extend-ignore=E203,W503` and `black --check` (non-blocking today).
- Keep type hints on new functions.
- Add comments only where the code is not self-explanatory.

## Troubleshooting

| Problem                                           | Fix                                                                           |
| ------------------------------------------------- | ----------------------------------------------------------------------------- |
| `ModuleNotFoundError: No module named 'src'`      | Run `pytest`/`uvicorn` from inside `orchestrator/` or `sample-app/`           |
| `RuntimeError: Redis connection failed` on import | Start Redis, or patch it in tests                                             |
| `RuntimeError: Kubernetes config failed`          | Make sure `kubectl cluster-info` works, or patch `kubernetes.config` in tests |
| `ImagePullBackOff` locally                        | `make load-images`; manifests use `imagePullPolicy: IfNotPresent`             |
| Orchestrator pod `CreateContainerConfigError`     | Create the `github-token` Secret in the `orchestrator` namespace              |
| Port already in use                               | `lsof -i :8000` and stop the process, or change the local port                |
