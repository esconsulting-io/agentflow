from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import shlex
import tomllib

import pytest
import yaml

pytestmark = pytest.mark.unit

WORKFLOWS_DIR = Path(".github/workflows")


def _workflow(path: str) -> dict:
    return yaml.safe_load((WORKFLOWS_DIR / path).read_text(encoding="utf-8"))


def _triggers(workflow: dict):
    """Return GitHub Actions triggers from PyYAML's YAML 1.1 bool-key parsing."""
    return workflow.get("on", workflow.get(True))


def _walk(value) -> Iterator[dict]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def test_active_checkout_steps_do_not_persist_github_token() -> None:
    checkout_steps = []
    for workflow_path in WORKFLOWS_DIR.glob("*.yml"):
        workflow = _workflow(workflow_path.name)
        checkout_steps.extend(
            (workflow_path.name, node)
            for node in _walk(workflow)
            if isinstance(node.get("uses"), str) and node["uses"].startswith("actions/checkout@")
        )
    for workflow_path in WORKFLOWS_DIR.glob("*.yaml"):
        workflow = _workflow(workflow_path.name)
        checkout_steps.extend(
            (workflow_path.name, node)
            for node in _walk(workflow)
            if isinstance(node.get("uses"), str) and node["uses"].startswith("actions/checkout@")
        )

    assert checkout_steps, "Expected at least one GitHub Actions checkout step"
    for workflow_path, step in checkout_steps:
        assert step.get("with", {}).get("persist-credentials") is False, (
            f"{workflow_path} checkout step must set persist-credentials: false"
        )


def test_ci_workflow_keeps_global_permissions_read_only() -> None:
    workflow = _workflow("ci.yml")

    assert workflow["permissions"] == {"contents": "read"}
    assert "pull-requests" not in workflow["permissions"]


def test_ci_reports_protected_deploy_file_changes() -> None:
    workflow = _workflow("ci.yml")
    job = workflow["jobs"]["protected-deploy-files"]

    assert job["if"] == "github.event_name == 'pull_request'"
    checkout_step = next(step for step in job["steps"] if step.get("uses") == "actions/checkout@v6")
    assert checkout_step["with"]["persist-credentials"] is False
    assert checkout_step["with"]["fetch-depth"] == 0

    guard_script = next(step["run"] for step in job["steps"] if step.get("name") == "Report deployment file changes")
    assert "--diff-filter=ACMRD" in guard_script
    assert ".github/workflows/deploy.y*ml" in guard_script
    assert ".github/workflows/publish-image.yml" in guard_script
    assert ".github/workflows/provision-tenant.yml" in guard_script
    assert ".github/scripts/*" in guard_script
    assert "::notice file=$file::Deployment-sensitive file changed" in guard_script
    assert "Review these deployment-sensitive files carefully" in guard_script
    assert "::error file=$file::Protected deployment file changed" not in guard_script


def test_ci_only_comment_job_can_write_report_comment() -> None:
    workflow = _workflow("ci.yml")
    jobs = workflow["jobs"]

    assert jobs["test"]["permissions"] == {"contents": "read"}
    assert jobs["comment-test-report"]["permissions"] == {
        "contents": "read",
        "pull-requests": "write",
    }
    for job_name, job in jobs.items():
        if job_name != "comment-test-report":
            assert "pull-requests" not in job.get("permissions", {}), f"{job_name} should not get PR-write access"


def test_ci_pr_comment_writer_has_matching_pull_request_permission() -> None:
    workflow = _workflow("ci.yml")
    comment_steps = []
    for job_name, job in workflow["jobs"].items():
        for step in job.get("steps", []):
            if (
                step.get("name") == "Post test report comment on PR"
                and isinstance(step.get("uses"), str)
                and step["uses"].startswith("actions/github-script@")
            ):
                comment_steps.append((job_name, step))

    assert comment_steps, "Expected CI to publish the test report PR comment"
    assert len(comment_steps) == 1
    job_name, comment_step = comment_steps[0]
    assert job_name == "comment-test-report"
    comment_job = workflow["jobs"][job_name]
    assert comment_job["needs"] == "test"
    assert "github.event_name == 'pull_request'" in comment_job["if"]
    script = comment_step.get("with", {}).get("script", "")
    assert "github.rest.issues.createComment" in script
    assert "Resource not accessible by integration" in script
    assert "core.warning" in script
    assert comment_job["permissions"].get("pull-requests") == "write"


def test_ci_uploads_junit_and_markdown_reports_for_comment_job() -> None:
    workflow = _workflow("ci.yml")
    upload_steps = [
        step
        for step in workflow["jobs"]["test"]["steps"]
        if step.get("name") == "Upload test reports" and step.get("uses") == "actions/upload-artifact@v7"
    ]

    assert upload_steps, "Expected test job to upload report artifacts"
    uploaded_paths = upload_steps[0]["with"]["path"]
    assert "test-reports/pytest-junit.xml" in uploaded_paths
    assert "test-reports/ci-summary.md" in uploaded_paths
    assert "coverage" not in uploaded_paths


def test_test_reporting_is_junit_only_and_coverage_is_opt_in() -> None:
    workflow_text = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
    wrapper_text = Path("scripts/run_ci_tests.sh").read_text(encoding="utf-8")
    makefile_text = Path("Makefile").read_text(encoding="utf-8")
    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    default_addopts = shlex.split(pyproject["tool"]["pytest"]["ini_options"]["addopts"])

    assert "coverage.xml" not in workflow_text
    assert "Coverage report" not in workflow_text
    assert "Lowest coverage packages" not in workflow_text
    assert "test-reports/pytest-junit.xml" in workflow_text
    assert "<summary>Slowest tests</summary>" in workflow_text
    assert "<summary>Suite breakdown</summary>" in workflow_text

    assert (
        'CI_TEST_MARK_EXPRESSION="${CI_TEST_MARK_EXPRESSION:-not real_api and not flaky and not slow and not very_slow '
        'and not live and not performance}"'
    ) in wrapper_text
    assert '-o "addopts=--strict-markers"' in wrapper_text
    assert '--junitxml="${CI_REPORT_DIR}/pytest-junit.xml"' in wrapper_text
    assert "--cov" not in wrapper_text
    assert not any(option.startswith("--cov") for option in default_addopts)
    assert "coverage: ## Run core tests with opt-in coverage reporting" in makefile_text
    assert "--cov=framework --cov=app --cov=tools --cov-report=term-missing" in makefile_text


def test_legacy_deploy_workflow_is_manual_only_and_disabled() -> None:
    workflow = _workflow("deploy.yaml")

    assert workflow["permissions"] == {"contents": "read"}
    assert set(_triggers(workflow)) == {"workflow_dispatch"}

    jobs = workflow["jobs"]
    assert set(jobs) == {"disabled"}
    run_script = jobs["disabled"]["steps"][0]["run"]
    assert "legacy in-repo deploy workflow is intentionally disabled" in run_script
    assert ".github/workflows/publish-image.yml" in run_script
    assert "agentflow-infra" in run_script
    assert "exit 1" in run_script


def test_publish_image_workflow_uses_only_oidc_and_read_permissions() -> None:
    workflow = _workflow("publish-image.yml")

    assert workflow["permissions"] == {
        "contents": "read",
        "id-token": "write",
    }


def test_publish_image_workflow_is_dev_first_with_manual_prod() -> None:
    workflow = _workflow("publish-image.yml")

    triggers = _triggers(workflow)
    push_config = triggers["push"]
    assert push_config["branches"] == ["main"]
    assert ".github/**" in push_config["paths-ignore"]

    dispatch_inputs = triggers["workflow_dispatch"]["inputs"]
    assert dispatch_inputs["environment"]["default"] == "dev"
    assert dispatch_inputs["environment"]["options"] == ["dev", "prod"]

    job = workflow["jobs"]["publish"]
    assert job["if"] == "github.repository == 'esconsulting-io/agentflow'"
    assert job["environment"] == "${{ github.event_name == 'workflow_dispatch' && inputs.environment || 'dev' }}"
    assert job["env"]["DEPLOY_ENV"] == "${{ github.event_name == 'workflow_dispatch' && inputs.environment || 'dev' }}"


def test_publish_image_workflow_pushes_only_pinned_ecr_images() -> None:
    workflow = _workflow("publish-image.yml")
    steps = workflow["jobs"]["publish"]["steps"]

    configure_aws_step = next(step for step in steps if step.get("uses") == "aws-actions/configure-aws-credentials@v6")
    assert configure_aws_step["with"]["role-to-assume"] == "${{ env.AWS_ROLE_TO_ASSUME }}"

    metadata_script = next(step["run"] for step in steps if step.get("name") == "Generate image metadata")
    assert 'image_tag="${IMAGE_TAG_INPUT:-git-${short_sha}}"' in metadata_script
    assert "aws ecr describe-repositories" in metadata_script
    assert "agentflow-${DEPLOY_ENV}" in metadata_script

    build_script = next(step["run"] for step in steps if step.get("name") == "Build image")
    assert "--target production" in build_script
    assert '--tag "${{ steps.image.outputs.image }}"' in build_script
    assert '--tag "${{ steps.image.outputs.latest_image }}"' in build_script

    push_script = next(step["run"] for step in steps if step.get("name") == "Push image")
    assert 'docker push "${{ steps.image.outputs.image }}"' in push_script
    assert 'docker push "${{ steps.image.outputs.latest_image }}"' in push_script


def test_provision_tenant_workflow_dispatches_infra_for_dev_or_prod() -> None:
    workflow = _workflow("provision-tenant.yml")

    assert workflow["permissions"] == {"contents": "read"}
    dispatch_inputs = _triggers(workflow)["workflow_dispatch"]["inputs"]
    assert set(dispatch_inputs) == {"environment", "tenant", "confirm_tenant"}
    assert dispatch_inputs["environment"]["default"] == "dev"
    assert dispatch_inputs["environment"]["options"] == ["dev", "prod"]

    job = workflow["jobs"]["dispatch"]
    assert job["environment"] == "${{ inputs.environment }}"
    assert "AWS_ROLE_TO_ASSUME" not in job["env"]

    validate_script = next(step["run"] for step in job["steps"] if step.get("name") == "Validate request")
    assert "confirm_tenant must exactly match tenant" in validate_script
    assert "^[a-z0-9][a-z0-9_-]{0,62}$" in validate_script
    assert "WORKFLOW_DISPATCH_TOKEN" in validate_script

    dispatch_step = next(step for step in job["steps"] if step.get("name") == "Dispatch infrastructure provisioning")
    assert dispatch_step["uses"] == "esconsulting-io/actions/workflow-dispatch@main"
    assert dispatch_step["with"]["repository"] == "esconsulting-io/agentflow-infra"
    assert dispatch_step["with"]["workflow"] == "provision-tenant.yml"
    assert dispatch_step["with"]["ref"] == "main"
    assert dispatch_step["with"]["wait"] == "true"
    assert "steps.request.outputs.tenant" in dispatch_step["with"]["inputs-json"]


def test_deploy_workflow_does_not_depend_on_shared_ecs_env_script() -> None:
    workflow_text = "\n".join(
        [
            (WORKFLOWS_DIR / "deploy.yaml").read_text(encoding="utf-8"),
            (WORKFLOWS_DIR / "publish-image.yml").read_text(encoding="utf-8"),
        ]
    )

    assert ".github/scripts/prepare_ecs_task_env.sh" not in workflow_text
    assert not Path(".github/scripts/prepare_ecs_task_env.sh").exists()


def test_github_actions_do_not_reference_syncly_owned_workflows_or_deploy_targets() -> None:
    workflow_text = "\n".join(path.read_text(encoding="utf-8") for path in WORKFLOWS_DIR.glob("*.y*ml"))

    assert "SynclyUS/" not in workflow_text
    assert "agent.next.syncly" not in workflow_text
    assert "syncly-api-cluster" not in workflow_text


def test_ci_bandit_scan_excludes_virtualenv_and_uses_high_severity_gate() -> None:
    workflow = _workflow("ci.yml")
    security_steps = workflow["jobs"]["security"]["steps"]
    bandit_script = next(step["run"] for step in security_steps if step.get("name") == "Static security scan")

    assert "-x './tests,./migrations,./.venv'" in bandit_script
    assert "--severity-level high" in bandit_script
    assert "--confidence-level high" in bandit_script
