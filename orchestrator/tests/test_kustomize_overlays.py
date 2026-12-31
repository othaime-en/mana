"""Every environment is rendered from the same manifests, and renders completely."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
OVERLAYS = ROOT / "kubernetes" / "overlays"
ENVIRONMENTS = ["local", "dev", "production"]

pytestmark = pytest.mark.skipif(shutil.which("kustomize") is None, reason="needs kustomize")


def render(environment: str) -> dict:
    output = subprocess.run(
        ["kustomize", "build", str(OVERLAYS / environment)],
        capture_output=True, text=True, check=True,
    ).stdout
    return {
        (doc["kind"], doc["metadata"].get("namespace"), doc["metadata"]["name"]): doc
        for doc in yaml.safe_load_all(output)
    }


def containers(doc: dict) -> list:
    return doc["spec"]["template"]["spec"]["containers"]


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_each_environment_ships_workloads_and_their_guard_rails(environment):
    objects = render(environment)

    for namespace in ("production", "staging"):
        assert ("Deployment", namespace, "sample-app") in objects
        assert ("NetworkPolicy", namespace, "default-deny-all") in objects
        assert ("ResourceQuota", namespace, f"{namespace}-quota") in objects
        assert ("Role", namespace, "mana-orchestrator") in objects
    assert ("Deployment", "orchestrator", "orchestrator") in objects
    assert ("StatefulSet", "orchestrator", "redis") in objects
    assert ("ConfigMap", "orchestrator", "mana-policy") in objects
    assert ("NetworkPolicy", "orchestrator", "orchestrator-netpol") in objects


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_staging_is_labelled_as_staging(environment):
    (container,) = containers(render(environment)[("Deployment", "staging", "sample-app")])

    assert {"name": "ENVIRONMENT", "value": "staging"} in container["env"]


@pytest.mark.parametrize("environment", ["dev", "production"])
def test_cluster_environments_pull_from_the_registry(environment):
    images = [
        container["image"]
        for (kind, _, _), doc in render(environment).items()
        if kind == "Deployment"
        for container in containers(doc)
    ]

    assert images and all(image.startswith("ghcr.io/") for image in images)


def test_a_missing_github_token_does_not_stop_the_orchestrator():
    (container,) = containers(render("local")[("Deployment", "orchestrator", "orchestrator")])
    (token,) = [item for item in container["env"] if item["name"] == "GITHUB_TOKEN"]

    assert token["valueFrom"]["secretKeyRef"]["optional"] is True


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_routes_attach_to_a_gateway_that_admits_their_namespace(environment):
    objects = render(environment)
    gateway = objects[("Gateway", "envoy-gateway-system", "mana")]
    (listener,) = gateway["spec"]["listeners"]
    (expression,) = listener["allowedRoutes"]["namespaces"]["selector"]["matchExpressions"]
    routes = {namespace: doc for (kind, namespace, _), doc in objects.items() if kind == "HTTPRoute"}

    assert not [key for key in objects if key[0] == "Ingress"]
    assert set(routes) == set(expression["values"]) == {"production", "staging"}
    for route in routes.values():
        assert route["spec"]["parentRefs"] == [{"name": "mana", "namespace": "envoy-gateway-system"}]
    assert routes["staging"]["spec"]["hostnames"] == ["sample-app.staging.local"]
