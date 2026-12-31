# Actions Runner Controller and one scale set for deploy jobs. Runners live in
# the namespace the orchestrator's NetworkPolicy admits, and deploy with their
# own ServiceAccount (kubernetes/security/ci-deployer-rbac.yaml), so no
# kubeconfig is stored in GitHub.
resource "kubernetes_namespace_v1" "runners" {
  metadata {
    name = "ci-runners"
    labels = {
      "pod-security.kubernetes.io/enforce" = "restricted"
    }
  }
}

resource "kubernetes_service_account_v1" "deployer" {
  metadata {
    name      = "mana-deployer"
    namespace = kubernetes_namespace_v1.runners.metadata[0].name
  }
}

resource "helm_release" "controller" {
  name             = "arc"
  repository       = "oci://ghcr.io/actions/actions-runner-controller-charts"
  chart            = "gha-runner-scale-set-controller"
  version          = var.arc_version
  namespace        = "arc-systems"
  create_namespace = true

  values = [yamlencode({
    serviceAccount = { create = true, name = "arc-controller" }
  })]
}

resource "helm_release" "scale_set" {
  name       = var.scale_set_name
  repository = "oci://ghcr.io/actions/actions-runner-controller-charts"
  chart      = "gha-runner-scale-set"
  version    = var.arc_version
  namespace  = kubernetes_namespace_v1.runners.metadata[0].name

  values = [yamlencode({
    githubConfigUrl    = var.github_config_url
    githubConfigSecret = var.github_secret_name
    runnerScaleSetName = var.scale_set_name
    minRunners         = 0
    maxRunners         = var.max_runners
    controllerServiceAccount = {
      namespace = helm_release.controller.namespace
      name      = "arc-controller"
    }
    template = {
      spec = {
        serviceAccountName = kubernetes_service_account_v1.deployer.metadata[0].name
        securityContext = {
          runAsNonRoot   = true
          runAsUser      = 1001
          seccompProfile = { type = "RuntimeDefault" }
        }
        containers = [{
          name    = "runner"
          image   = var.runner_image
          command = ["/home/runner/run.sh"]
          resources = {
            requests = { cpu = "250m", memory = "512Mi" }
            limits   = { cpu = "1", memory = "1Gi" }
          }
          securityContext = {
            allowPrivilegeEscalation = false
            capabilities             = { drop = ["ALL"] }
          }
        }]
      }
    }
  })]
}
