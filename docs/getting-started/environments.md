# Environments and Delivery

There is one way to deploy MANA. **Terraform** owns infrastructure and platform charts; **Kustomize** owns every workload; `scripts/deploy.sh` runs the two in order.

| Environment  | Cluster          | Terraform root(s)                                          | Overlay                          | State |
| ------------ | ---------------- | ---------------------------------------------------------- | -------------------------------- | ----- |
| `local`      | Kind or Minikube | `terraform/environments/local`                             | `kubernetes/overlays/local`      | local file |
| `dev`        | EKS `mana-dev`   | `terraform/environments/aws-cluster`, then `aws-platform`  | `kubernetes/overlays/dev`        | S3 |
| `production` | EKS `mana-production` | the same two, with `production.tfvars`                | `kubernetes/overlays/production` | S3 |

!!! warning "What has been checked"
    The Terraform roots pass `validate`, and the manifests pass schema checks and a server-side dry run on a real API server. **No AWS environment has been applied**, and Envoy Gateway and the runner controller have not run on a cluster.

## Local

```bash
kind create cluster --name mana-demo
scripts/deploy.sh --env local                      # add --skip-monitoring on a small machine
```

The script builds and loads both images, applies Terraform (Envoy Gateway and, unless skipped, monitoring), applies the overlay and creates the secrets.

### Redeploying

Running the script again **keeps the image and `version` label that are live**, so it cannot undo a rollback or bring back a denied version. To change a version, name it with `--app-image` or `--orchestrator-image`. After rebuilding a local image under the same tag, restart the Deployment:

```bash
kubectl -n orchestrator rollout restart deployment/orchestrator
```

Do not use `kubectl apply -k kubernetes/overlays/...` on a running cluster: it applies the manifest's image over the live one.

## AWS

This costs money while it exists. The API server endpoint is opened only to the addresses you list.

```bash
# once: the state bucket
terraform -chdir=terraform/bootstrap init
terraform -chdir=terraform/bootstrap apply -var region=us-east-1 -var bucket_name=<unique-name>

export TF_STATE_BUCKET=<unique-name> AWS_REGION=us-east-1
export TF_VAR_api_allowed_cidrs='["203.0.113.7/32"]'
scripts/terraform.sh dev cluster apply
eval "$(scripts/terraform.sh dev cluster output -raw kubeconfig_command | tail -1)"

scripts/deploy.sh --env dev \
  --app-image ghcr.io/<owner>/mana/sample-app:<version>@sha256:<digest> \
  --orchestrator-image ghcr.io/<owner>/mana/orchestrator:<version>@sha256:<digest>
```

The first deploy must name both images. GHCR packages are private by default: make them public or add an `imagePullSecret`. The cluster enables NetworkPolicy enforcement in the VPC CNI and creates a default `gp3` StorageClass. The orchestrator has no IAM role because it calls no AWS API, and Redis runs in the cluster on an EBS volume.

Destroy in reverse order. Delete the Gateway first so that its load balancer is removed, then `scripts/terraform.sh dev platform destroy` and `scripts/terraform.sh dev cluster destroy`.

## Signed images

On pushes and manual deploys the build workflow signs both images with [cosign](https://docs.sigstore.dev/) using its GitHub OIDC identity and attaches an SPDX SBOM. The deploy workflow verifies the signature and the attestation before touching the cluster, then deploys `tag@sha256`. The signer must be `build-and-test.yml` of this repository **on the same git ref**.

```bash
cosign verify ghcr.io/<owner>/mana/sample-app@sha256:<digest> \
  --certificate-identity https://github.com/<owner>/mana/.github/workflows/build-and-test.yml@refs/heads/main \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Signatures are checked by the pipeline, not by the cluster: there is no admission policy yet.

## Deploy runners

GitHub-hosted runners cannot reach a local or private cluster. To run deploy jobs inside it:

1. Create a [GitHub App](https://docs.github.com/en/actions/how-tos/manage-runners/use-actions-runner-controller/authenticate-to-the-api) for the repository and store its credentials:
   ```bash
   kubectl create namespace ci-runners
   kubectl -n ci-runners create secret generic mana-runner-github \
     --from-literal=github_app_id=<id> --from-literal=github_app_installation_id=<id> \
     --from-file=github_app_private_key=<key.pem>
   ```
2. Set the Terraform variable `runner_github_url` to the repository URL. If you created the namespace first, import it: `terraform import 'module.runners[0].kubernetes_namespace_v1.runners' ci-runners`.
3. Set the repository variable `DEPLOY_RUNNER=mana-deploy`, the secret `ORCHESTRATOR_URL=http://orchestrator-service.orchestrator:8000`, and remove `KUBE_CONFIG`.

!!! danger "Public repositories"
    A pull request from a fork can change a workflow to target your runner. Require approval for all outside contributors' workflows before enabling runners.

## Upgrading an existing installation

- **Terraform** moved from `terraform/` to `terraform/environments/`, and the `namespaces`, `security`, `sample_app` and `orchestrator` modules are gone. The simplest upgrade of a local cluster is to delete it and deploy again. To keep it, run `terraform state rm` for those modules in the old state before any apply, or Terraform deletes the objects.
- **Ingress** objects are replaced by `HTTPRoute`; delete the old ones.
- `kubectl apply -f <directory>` no longer works on the manifest directories, which now hold a `kustomization.yaml`.
