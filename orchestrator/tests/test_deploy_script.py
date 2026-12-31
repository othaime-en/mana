"""deploy.sh never changes a live version by accident, and the Makefile calls real scripts."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "deploy.sh"

pytestmark = pytest.mark.skipif(shutil.which("kustomize") is None, reason="needs kustomize")

KUBECTL = r"""#!/usr/bin/env bash
case "$*" in
  "config current-context") echo "$STUB_CONTEXT" ;;
  "-n staging get deployment sample-app"*image*) [[ -z $STUB_LIVE ]] || printf '%s' "$STUB_LIVE" ;;
  "-n staging get deployment sample-app"*version*) printf '0.9.0' ;;
  *"get deployment"*) exit 1 ;;
  kustomize*) exec kustomize build "$2" ;;
  "apply -f "*rendered.yaml) cp "$3" "$STUB_APPLIED" ;;
  *"get secret"*go-template*) echo x ;;
  *"get secret"*) exit 0 ;;
  *) echo "unexpected: $*" >&2; exit 1 ;;
esac
"""


def deploy(tmp_path, *args, live="", context="kind-mana-demo"):
    stub = tmp_path / "kubectl"
    stub.write_text(KUBECTL)
    stub.chmod(0o755)
    applied = tmp_path / "applied.yaml"
    env = dict(
        os.environ,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        STUB_CONTEXT=context,
        STUB_LIVE=live,
        STUB_APPLIED=str(applied),
    )
    result = subprocess.run(
        [str(SCRIPT), "--skip-platform", "--skip-build", "--no-wait", *args],
        env=env, capture_output=True, text=True,
    )
    documents = yaml.safe_load_all(applied.read_text()) if applied.exists() else []
    return result, {
        doc["metadata"]["namespace"]: doc
        for doc in documents
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] == "sample-app"
    }


def image_of(deployment) -> str:
    return deployment["spec"]["template"]["spec"]["containers"][0]["image"]


def test_a_redeploy_keeps_the_version_that_is_live(tmp_path):
    live = "sample-app:0.9.0@sha256:" + "a" * 64

    result, apps = deploy(tmp_path, live=live)

    assert result.returncode == 0, result.stderr
    assert image_of(apps["staging"]) == live
    assert apps["staging"]["spec"]["template"]["metadata"]["labels"]["version"] == "0.9.0"
    assert image_of(apps["production"]) == "sample-app:1.0.0"


def test_a_named_image_replaces_the_live_one(tmp_path):
    result, apps = deploy(tmp_path, "--app-image", "repo/app:2.0.0", live="sample-app:0.9.0")

    assert result.returncode == 0, result.stderr
    assert {image_of(app) for app in apps.values()} == {"repo/app:2.0.0"}
    assert {app["spec"]["template"]["metadata"]["labels"]["version"] for app in apps.values()} == {"2.0.0"}


def test_a_first_cluster_deploy_needs_named_images(tmp_path):
    result, apps = deploy(
        tmp_path, "--env", "production", context="arn:aws:eks:us-east-1:1:cluster/mana-production"
    )

    assert result.returncode == 1 and not apps
    assert "--app-image" in result.stderr


def test_the_render_directory_is_removed(tmp_path):
    deploy(tmp_path)

    assert not list((ROOT / "kubernetes").glob(".render-*"))


@pytest.mark.parametrize("args, context", [
    ([], "arn:aws:eks:us-east-1:1:cluster/mana-production"),
    (["--env", "production"], "kind-mana-demo"),
    (["--env", "dev"], "arn:aws:eks:us-east-1:1:cluster/mana-production"),
])
def test_it_refuses_a_cluster_that_does_not_match_the_environment(tmp_path, args, context):
    result, apps = deploy(tmp_path, *args, context=context)

    assert result.returncode == 1
    assert "context" in result.stderr and not apps


def test_it_rejects_an_image_that_would_break_the_patch(tmp_path):
    result, apps = deploy(tmp_path, "--app-image", 'x" , bad: "y')

    assert result.returncode == 1 and not apps


def test_every_script_the_makefile_calls_exists():
    referenced = set(re.findall(r"scripts/[\w./-]+", (ROOT / "Makefile").read_text()))

    assert referenced
    assert not [path for path in referenced if not (ROOT / path).is_file()]
