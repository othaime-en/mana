"""Static checks on the GitHub Actions workflows that feed the webhook."""

import re
from pathlib import Path

import pytest

WORKFLOWS_DIR = Path(__file__).resolve().parents[2] / ".github" / "workflows"

pytestmark = pytest.mark.skipif(
    not WORKFLOWS_DIR.is_dir(), reason="workflows are not available in this checkout"
)


def workflow_text(name: str) -> str:
    return (WORKFLOWS_DIR / name).read_text()


def all_workflow_texts() -> dict[str, str]:
    return {path.name: path.read_text() for path in WORKFLOWS_DIR.glob("*.yml")}


@pytest.mark.parametrize("token", ["uuidgen", "date +%s"])
def test_no_workflow_derives_identity_from_a_value_that_changes_per_rerun(token):
    offenders = [name for name, text in all_workflow_texts().items() if token in text]
    assert offenders == []


def test_deploy_workflow_derives_deployment_id_from_run_id_and_namespace():
    text = workflow_text("deploy-environment.yml")
    assert re.search(r"deployment_id=deploy-\$\{GITHUB_RUN_ID\}-\$\{NAMESPACE\}", text)


def test_deploy_workflow_no_longer_accepts_a_caller_supplied_deployment_id():
    assert "deployment-id" not in workflow_text("deploy-environment.yml")
    assert "deployment-id" not in workflow_text("main-pipeline.yml")


NOTIFY_SCRIPT = WORKFLOWS_DIR.parents[1] / "scripts" / "notify-orchestrator.sh"


def test_webhook_payloads_report_run_attempt():
    assert "GITHUB_RUN_ATTEMPT" in NOTIFY_SCRIPT.read_text()


STEP_OUTPUT = r'echo "{name}=([a-z_]+)"'
PAYLOAD_FIELD = r"MANA_{name}: ([a-z_]+)[ \t]*$"


def emitted(pattern: str, *file_names: str) -> set[str]:
    return {
        match
        for name in file_names
        for match in re.findall(pattern, workflow_text(name), re.MULTILINE)
    }


def emitted_failure_types() -> set[str]:
    deploy = emitted(STEP_OUTPUT.format(name="failure_type"), "deploy-environment.yml")
    build = set(re.findall(r'FAILURE_TYPE="([a-z_]+)"', workflow_text("build-and-test.yml")))
    return deploy | build


def emitted_statuses() -> set[str]:
    return emitted(
        STEP_OUTPUT.format(name="status"), "deploy-environment.yml"
    ) | emitted(
        PAYLOAD_FIELD.format(name="STATUS"), "deploy-environment.yml", "build-and-test.yml"
    )


def payload(status: str, failure_type: str | None) -> dict:
    return {
        "deployment_id": "deploy-1-production",
        "namespace": "production",
        "app_name": "sample-app",
        "version": "v1a2b3c4",
        "status": status,
        "failure_type": failure_type,
        "metadata": {"workflow_run_id": "1", "run_attempt": "1"},
    }


def test_workflows_emit_the_values_this_contract_covers():
    assert {"build_failure", "test_failure", "smoke_test_failure"} <= emitted_failure_types()
    assert {"in_progress", "success", "failed"} <= emitted_statuses()


def test_every_failure_type_a_workflow_can_send_is_accepted(api):
    for failure_type in emitted_failure_types():
        parsed = api.WebhookPayload.model_validate(payload("failed", failure_type))
        assert parsed.failure_type.value == failure_type


def test_every_status_a_workflow_can_send_is_accepted(api):
    for status in emitted_statuses():
        failure_type = "deployment_failure" if status == "failed" else ""
        parsed = api.WebhookPayload.model_validate(payload(status, failure_type))
        assert parsed.status.value == status


def test_orchestrator_is_the_only_rollback_owner():
    offenders = [
        name for name, text in all_workflow_texts().items() if "rollout undo" in text
    ]
    assert offenders == []


def workflow_run_blocks() -> list[tuple[str, str]]:
    import yaml

    blocks = []
    for name, text in all_workflow_texts().items():
        for job in (yaml.safe_load(text).get("jobs") or {}).values():
            for step in job.get("steps") or []:
                if "run" in step:
                    blocks.append((name, step["run"]))
    return blocks


def test_no_run_block_expands_a_secret_inline():
    offenders = [name for name, run in workflow_run_blocks() if "secrets." in run]
    assert offenders == []


def test_workflows_reach_the_orchestrator_only_through_the_signing_script():
    offenders = [name for name, run in workflow_run_blocks() if "webhook/deployment" in run]
    assert offenders == []


@pytest.mark.parametrize("name", ["deploy-environment.yml", "build-and-test.yml"])
def test_every_notify_step_passes_the_signing_secret(name):
    import yaml

    steps = [
        step
        for job in yaml.safe_load(workflow_text(name))["jobs"].values()
        for step in job.get("steps") or []
        if "notify-orchestrator.sh" in step.get("run", "")
    ]
    assert steps
    for step in steps:
        assert step["env"]["MANA_WEBHOOK_SECRET"] == "${{ secrets.MANA_WEBHOOK_SECRET }}"


def test_kubeconfig_is_written_outside_the_workspace():
    text = workflow_text("deploy-environment.yml")
    assert "> kubeconfig" not in text and "KUBECONFIG=./kubeconfig" not in text


USES = re.compile(r"^\s*(?:-\s+)?uses:\s+(\S+)", re.MULTILINE)


def test_every_third_party_action_is_pinned_to_a_commit_sha():
    unpinned = [
        f"{name}: {ref}"
        for name, text in all_workflow_texts().items()
        for ref in USES.findall(text)
        if not ref.startswith("./") and not re.fullmatch(r".+@[0-9a-f]{40}", ref)
    ]
    assert unpinned == []


def test_every_workflow_declares_least_privilege_permissions():
    import yaml

    missing = []
    for name, text in all_workflow_texts().items():
        workflow = yaml.safe_load(text)
        jobs = workflow.get("jobs", {}).values()
        if "permissions" not in workflow and not all("permissions" in job for job in jobs):
            missing.append(name)
    assert missing == []


def test_scanners_that_gate_changes_are_not_advisory():
    import yaml

    workflow = yaml.safe_load(workflow_text("security-scan.yml"))
    for job_name in ("dependency-audit", "container-scan", "code-scan"):
        for step in workflow["jobs"][job_name]["steps"]:
            assert not step.get("continue-on-error"), f"{job_name}: {step.get('name')}"
    gate = [
        step for step in workflow["jobs"]["container-scan"]["steps"]
        if step.get("with", {}).get("exit-code") == "1"
    ]
    assert gate and gate[0]["with"]["severity"] == "CRITICAL"


def test_orchestrator_tests_run_against_a_real_redis_that_cannot_be_skipped():
    import yaml

    job = yaml.safe_load(workflow_text("build-and-test.yml"))["jobs"]["orchestrator-tests"]
    assert job["services"]["redis"]["image"].startswith("redis:")
    assert job["env"]["REQUIRE_REDIS_TESTS"] == "1"
    assert job["env"]["MANA_TEST_REDIS_URL"].startswith("redis://localhost:6379")
    gate = next(s["run"] for s in job["steps"] if "pytest" in s.get("run", ""))
    assert int(re.search(r"--cov-fail-under=(\d+)", gate).group(1)) >= 85


def deploy_steps() -> dict:
    import yaml

    (job,) = yaml.safe_load(workflow_text("deploy-environment.yml"))["jobs"].values()
    return {step.get("id") or step["name"]: (index, step) for index, step in enumerate(job["steps"])}


def test_a_denied_version_is_refused_before_anything_is_deployed():
    steps = deploy_steps()
    start_index, start = steps["start"]
    refuse_index, refuse = steps["Refuse a denied version"]

    assert start["run"] == "scripts/notify-orchestrator.sh"
    assert start["env"]["MANA_STATUS"] == "in_progress"
    assert refuse["if"] == "steps.start.outputs.denied == 'true'"
    assert start_index < refuse_index < steps["deploy"][0]


def test_a_refused_version_reports_no_result_that_could_start_retries():
    steps = deploy_steps()

    assert "steps.start.outputs.denied != 'true'" in steps["status"][1]["if"]
    assert "steps.start.outputs.denied != 'true'" in steps["Notify deployment result"][1]["if"]


def test_pushed_images_are_signed_by_digest_with_an_sbom():
    text = workflow_text("build-and-test.yml")

    assert text.count("cosign sign --yes") == 2
    assert text.count("cosign attest --yes --type spdxjson") == 2
    assert "id-token: write" in text and "id-token: write" in workflow_text("main-pipeline.yml")


def test_a_deploy_verifies_the_signer_before_it_touches_the_cluster():
    text = workflow_text("deploy-environment.yml")

    assert text.index("cosign verify --certificate-identity") < text.index("kubectl set image")
    assert "build-and-test.yml@${GITHUB_REF}" in text
    assert "certificate-identity-regexp" not in text
    assert "${{ inputs.version }}@${{ inputs.image-digest }}" in text
