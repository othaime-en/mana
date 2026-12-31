# CI/CD Integration

MANA learns about deployments from your CI/CD pipeline and, for retries, acts on that pipeline by asking GitHub to re-run a workflow. This guide explains how the shipped GitHub Actions workflows are wired to the orchestrator, how to set the integration up, what the pipeline sends and when, and how to adapt it to your own workflows.

For the endpoint contract see the [API Reference](../reference/api.md#post-webhookdeployment); for what the orchestrator does with each event see [Data Flow](../architecture/data-flow.md).

## How the Pieces Fit

![CI/CD integration: a push or manual dispatch starts main-pipeline.yml, which runs build-and-test, local-deployment-test and (manual dispatch only) deploy-environment; the workflows send webhooks to the Orchestrator, which records successful versions and, on failure, re-runs the workflow via the GitHub API before rolling back](../assets/diagrams/cicd-integration-overview.svg)

Two directions of integration:

1. **Pipeline to MANA**: HTTP `POST /webhook/deployment` events (no GitHub credentials needed, only `ORCHESTRATOR_URL`).
2. **MANA to pipeline**: the orchestrator calls GitHub's workflow re-run API using `GITHUB_TOKEN` and `GITHUB_REPO`.

## What the Shipped Workflows Send

| When                     | Workflow / step                                                       | `status`              | `failure_type`                    | `namespace`               | Has `workflow_run_id` |
| ------------------------ | --------------------------------------------------------------------- | --------------------- | --------------------------------- | ------------------------- | --------------------- |
| Build or unit tests fail | `build-and-test.yml`, "Notify orchestrator on failure"                | `failed`              | `build_failure` or `test_failure` | `ci`                      | no                    |
| Deploy starts            | `deploy-environment.yml`, "Notify deployment start"                   | `in_progress`         | none                              | `staging` or `production` | yes                   |
| Deploy ends              | `deploy-environment.yml`, "Notify deployment result" (`if: always()`) | `success` or `failed` | see below                         | `staging` or `production` | yes                   |

The result step derives the outcome from the earlier steps:

| Outcome                                          | `status`  | `failure_type`         |
| ------------------------------------------------ | --------- | ---------------------- |
| Deploy, health check and smoke tests all succeed | `success` | empty                  |
| Health-check step failed                         | `failed`  | `health_check_failure` |
| `kubectl set image`/`rollout status` failed      | `failed`  | `deployment_failure`   |
| Anything else (smoke tests)                      | `failed`  | `smoke_test_failure`   |

Deployments are only triggered by **manual dispatch** (`workflow_dispatch` with `deploy_target` set to `staging` or `production`). A push to `main` or `develop` builds, tests and validates in Kind but does not deploy. Because only the deploy workflow sends `success` events, the orchestrator learns a "known good" version only after a successful manual deploy. Until then, rollback relies on the ReplicaSet fallback.

## Setup

### 1. Run the orchestrator and make it reachable

Deploy the orchestrator and Redis (see [Getting Started](../getting-started/index.md) or `make deploy-app`). The orchestrator's Service is `ClusterIP`, so GitHub-hosted runners cannot reach it as is. Choose one:

| Option                                            | Notes                                                                                                         |
| ------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| **Self-hosted runner inside the network**         | Best fit: no public exposure. Point `ORCHESTRATOR_URL` at `http://orchestrator-service.orchestrator.svc:8000` |
| **Ingress or load balancer with authentication**  | Put an auth proxy (OAuth2 proxy, API gateway, mTLS) in front, or restrict by source IP                        |
| **Private tunnel** (Tailscale, Cloudflare Tunnel) | Convenient for demos                                                                                          |

!!! danger
The webhook endpoint has no built-in authentication. Do not expose it directly to the internet: anyone could submit forged failure events and trigger rollbacks. See [Security](../about/security.md).

### 2. Add repository secrets

In **Settings, Secrets and variables, Actions**:

| Secret             | Value                                                                                                                                                                       |
| ------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ORCHESTRATOR_URL` | Base URL, no trailing slash (for example `https://mana.internal.example.com`). If empty, webhook steps are skipped                                                          |
| `MANA_WEBHOOK_SECRET` | The orchestrator's `webhook-secret`: `kubectl -n orchestrator get secret orchestrator-secrets -o jsonpath='{.data.webhook-secret}' \| base64 -d \| gh secret set MANA_WEBHOOK_SECRET`. Every webhook is signed with it |
| `KUBE_CONFIG`      | `base64 -w0` of a kubeconfig for the `ci-deployer` ServiceAccount (`kubernetes/security/ci-deployer-rbac.yaml`), which can only patch Deployments and read pods in `production` and `staging`. Not an admin kubeconfig |

Images are pushed with the workflow's `GITHUB_TOKEN` (`packages: write`), so no registry token is needed. If the first push is refused, give this repository write access to the package under the package's settings.

### 3. Give the orchestrator permission to re-run workflows

Create a fine-grained personal access token for the repository with **Actions: Read and write** (or a classic token with `repo` and `workflow`), then store it:

```bash
kubectl create secret generic github-token \
  --from-literal=token="<token>" -n orchestrator
```

Set `GITHUB_REPO` to `owner/repo` in `orchestrator/k8s/deployment.yaml` (it ships as `othaime-en/mana`, marked `# REPLACE THIS`) and restart the orchestrator. Confirm:

```bash
curl -s $MANA/health | jq .github_integration     # true
```

### 4. Prepare the target cluster

The deploy job runs `kubectl set image deployment/sample-app sample-app=ghcr.io/<owner>/<repo>/sample-app:<version> -n <namespace>`, so the `sample-app` Deployment (with a container named `sample-app`) must already exist in `staging` and/or `production`, and the cluster must be able to pull from GHCR (an image pull secret if the package is private). Create them with `scripts/deploy.sh` first. The job verifies the image signature and deploys `tag@sha256`; see [Signed images](../getting-started/environments.md#signed-images) and [Deploy runners](../getting-started/environments.md#deploy-runners).

### 5. Use GitHub Environments (optional but recommended)

`deploy-environment.yml` runs in the `staging` or `production` [environment](https://docs.github.com/en/actions/deployment/targeting-different-environments). GitHub creates them on first use; add required reviewers on `production` to gate deployments.

### 6. Trigger a deployment

**Actions, Mana Self-Healing Pipeline, Run workflow**, choose `staging`. Watch the run, then the orchestrator:

```bash
kubectl logs -n orchestrator -l app=orchestrator -f | grep -E "webhook|AUDIT"
curl -s -H "X-API-Key: $MANA_API_KEY" "$MANA/deployments/recent?namespace=staging" | jq
```

After a successful run the Redis key `last_successful:staging:sample-app` holds the deployed version.

## Webhook Contract in Brief

```json
{
  "deployment_id": "deploy-<run_id>-staging",
  "namespace": "staging",
  "app_name": "sample-app",
  "version": "v1a2b3c4",
  "status": "in_progress | success | failed",
  "failure_type": "build_failure | test_failure | deployment_failure | health_check_failure | smoke_test_failure | timeout",
  "metadata": {
    "commit": "<sha>",
    "author": "<actor>",
    "branch": "<ref>",
    "workflow_run_id": "<github.run_id>",
    "run_attempt": "<github.run_attempt>"
  }
}
```

Rules that matter:

- `deployment_id` must be **stable across retry attempts** of the same logical deployment, or the retry counter resets. The shipped workflows use `deploy-<github.run_id>-<namespace>`, which a GitHub re-run keeps, and derive `version` from the commit SHA (`v<sha7>`) for the same reason.
- `app_name` must equal the Kubernetes Deployment name, its `app` label and its container name.
- `version` must equal the image tag you deploy, since rollback swaps tags.
- `workflow_run_id` must be present on every webhook for a deployment that you want retried.
- `failure_type` must be one of the six accepted values, and is required when `status` is `failed`. An empty string is treated as absent. Unknown `status` or `failure_type` values are rejected with HTTP 422.

## How a Retry Plays Out

1. A deploy job fails; its last step posts `status=failed` with `workflow_run_id`.
2. The orchestrator replies immediately with `action: retry` and queues a durable job in Redis, due after the backoff.
3. When the job is due (10 s, 20 s, 40 s by default) whichever replica claims it calls `POST /repos/<repo>/actions/runs/<run_id>/rerun`. A restart or a killed pod in between does not lose the retry: another replica picks the job up.
4. GitHub starts a new attempt of the **same run**. The attempt posts its own `in_progress` and `success` or `failed` events.
5. When the policy says so (a deployment failure's second failure by default, or the first failure of a health check), the orchestrator replies `action: rollback` and queues a rollback job. The job takes a lock for the application, checks that the failed version is still the live one, patches the Deployment back to the last good version, verifies it, and sets the state to `rolled_back`. The webhook does not wait for it; poll `GET /deployment/<id>`.

The workflows never roll back themselves: the orchestrator is the only component that changes the image back. A health check failure is rolled back on the first failure, so the failed version is live only until the rollback is verified; the failures that are retried leave it live while the retries run.

After a rollback the failed version is on the deny-list. The deploy job's `in_progress` notification is answered `denied` for it, `scripts/notify-orchestrator.sh` exits 3 and sets the step output `denied=true`, and the job stops with an error before deploying. It reports no result, so the policy is not started for a deployment that never ran. See [Recovery Policy](../configuration/recovery-policy.md#circuit-breaker-and-deny-list).

Timing matters: GitHub allows a re-run only for a run that has finished. The result webhook is sent from inside the run, so a short backoff can reach GitHub while the run is still active and be rejected. MANA retries a 403, 409, 429 or 5xx answer with backoff (up to `JOB_MAX_ATTEMPTS`); after that the deployment is marked `failed` and an alert is sent. Watch `mana_github_api_requests_total{endpoint="rerun"}` and the orchestrator log for `GitHub answered` lines. Whether GitHub accepts a re-run of a run that is still in progress is still unverified (CORE-05).

## Recommended Workflow Changes

These small edits bring the workflows in line with the orchestrator's behaviour.

**1. Send `workflow_run_id` on build-stage failures** if you want them retried (add `"workflow_run_id": "${{ github.run_id }}"` to the `metadata` in `build-and-test.yml`). Note that these events use `namespace: ci`, for which there is no Deployment to roll back.

## Sending Webhooks Safely

- Call `scripts/notify-orchestrator.sh` with every value in `env:`. It builds the JSON with `jq -n --arg`, signs `<timestamp>.<body>` with HMAC-SHA256 and sends `X-Mana-Timestamp` and `X-Mana-Signature`. Never write `${{ secrets.* }}` or `${{ inputs.* }}` inside a `run:` block; `test_workflow_contract.py` fails if a workflow does.
- The script's timeout (360 s) exceeds the five-minute rollback wait, because the orchestrator answers a rollback synchronously.
- The shipped steps use `continue-on-error: true` and the script emits a `::warning::` annotation when delivery fails; do not ignore repeated warnings, and watch the `WebhookAuthenticationFailures` alert (a `401` means the secret differs).
- Run the notify step with `if: always()` so failures are reported even when earlier steps fail.

## Using Another CI System

Only the webhook half is CI-agnostic. Any system that can send the JSON above can feed MANA, and the orchestrator will record state, make decisions and perform rollbacks. Automatic **retries** are specific to GitHub Actions today because `trigger_github_workflow_rerun` calls GitHub's API. For other systems, either leave `GITHUB_TOKEN` unset (retries then log an error and no re-run happens) or extend the orchestrator with a re-run adapter for your system.

## Troubleshooting

| Symptom                                               | Likely cause                                                                           | Check                                                                                                                                   |
| ----------------------------------------------------- | -------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| Webhook steps print "Orchestrator URL not configured" | `ORCHESTRATOR_URL` secret empty                                                        | Repository secrets                                                                                                                      |
| `curl: (6)`, `(7)` or timeouts                        | Runner cannot reach the orchestrator                                                   | Use a self-hosted runner or tunnel; test with `curl $ORCHESTRATOR_URL/health` from the runner                                           |
| `::warning::Mana webhook not delivered` with `401`    | `MANA_WEBHOOK_SECRET` differs from the orchestrator's `webhook-secret`, or the runner clock is off by more than 300 s | Compare the secrets; rotate with `<new>,<old>` in `WEBHOOK_SECRET`                          |
| HTTP 422                                              | Payload missing a required field or malformed JSON                                     | Build with `jq`; compare with the contract above                                                                                        |
| HTTP 422 mentioning `failure_type`                    | Unknown `failure_type`, or `status: failed` without one                                | Use one of the six values in the contract above                                                                                         |
| `action: alert` with "missing workflow_run_id"        | The failure webhook has no `metadata.workflow_run_id`                                  | Send it on failure webhooks; build-stage failures currently omit it and always alert (see [Recommended changes](#recommended-workflow-changes)) |
| Retries scheduled but no new run starts               | Token lacks Actions write permission, wrong `GITHUB_REPO`, or the run was still active | Orchestrator logs: `permission denied`, `Failed to trigger re-run`                                                                      |
| Retries never end in a rollback                       | New `deployment_id` per attempt                                                        | Use `deploy-${GITHUB_RUN_ID}-<namespace>`                                                                                                         |
| `action: alert` with "No previous version"            | No successful deploy recorded and no versioned ReplicaSets                             | Run one successful deployment first, or ensure pods carry a `version` label                                                             |
| `kubectl set image` fails                             | Deployment or container is not named `sample-app`, or wrong namespace                  | `kubectl get deploy -n <ns> -o wide`                                                                                                    |
| `Error: KUBE_CONFIG secret not configured`            | Secret missing                                                                         | Add a base64-encoded kubeconfig                                                                                                         |
