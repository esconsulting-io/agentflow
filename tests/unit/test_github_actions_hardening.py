from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

WORKFLOWS_DIR = Path(".github/workflows")


def _workflow(path: str) -> dict:
    return yaml.safe_load((WORKFLOWS_DIR / path).read_text(encoding="utf-8"))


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


def test_ci_only_comment_job_can_write_report_comment() -> None:
    workflow = _workflow("ci.yml")
    jobs = workflow["jobs"]

    assert jobs["test"]["permissions"] == {"contents": "read"}
    assert jobs["comment-test-report"]["permissions"] == {
        "contents": "read",
        "issues": "write",
    }
    for job_name, job in jobs.items():
        if job_name != "comment-test-report":
            assert "issues" not in job.get("permissions", {}), f"{job_name} should not get issue-write access"


def test_ci_pr_comment_writer_has_matching_issue_permission() -> None:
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
    assert comment_job["permissions"].get("issues") == "write"


def test_ci_uploads_markdown_report_for_comment_job() -> None:
    workflow = _workflow("ci.yml")
    upload_steps = [
        step
        for step in workflow["jobs"]["test"]["steps"]
        if step.get("name") == "Upload test reports" and step.get("uses") == "actions/upload-artifact@v4"
    ]

    assert upload_steps, "Expected test job to upload report artifacts"
    uploaded_paths = upload_steps[0]["with"]["path"]
    assert "test-reports/ci-summary.md" in uploaded_paths


def test_deploy_workflow_uses_only_oidc_and_read_permissions() -> None:
    workflow = _workflow("deploy.yaml")

    assert workflow["permissions"] == {
        "contents": "read",
        "id-token": "write",
    }


def test_deploy_migrations_are_pinned_to_registered_new_image_revision() -> None:
    workflow = _workflow("deploy.yaml")
    jobs = workflow["jobs"]

    register_job = jobs["register-migration-task-def"]
    migrate_job = jobs["run-migrations"]

    assert register_job["outputs"]["revision_arn"] == "${{ steps.register-task-def.outputs.revision_arn }}"
    assert "register-migration-task-def" in migrate_job["needs"]
    assert "needs.register-migration-task-def.result == 'success'" in migrate_job["if"]

    run_task_script = next(
        step["run"] for step in migrate_job["steps"] if step.get("name") == "Run migration Fargate task"
    )
    assert 'MIGRATION_TASK_DEF="${{ needs.register-migration-task-def.outputs.revision_arn }}"' in run_task_script
    assert '--task-definition "$MIGRATION_TASK_DEF"' in run_task_script


def test_deploy_render_steps_scrub_stale_secret_refs_before_env_rendering() -> None:
    workflow = _workflow("deploy.yaml")
    jobs = workflow["jobs"]

    deploy_prepare_script = next(
        step["run"] for step in jobs["deploy"]["steps"] if step.get("name") == "Prepare environment variables"
    )
    migration_prepare_script = next(
        step["run"]
        for step in jobs["register-migration-task-def"]["steps"]
        if step.get("name") == "Prepare environment variables"
    )

    for script in (deploy_prepare_script, migration_prepare_script):
        assert "ENV_NAMES_JSON=$(cut -d= -f1 env-vars.txt | jq -R . | jq -s -c .)" in script
        assert ".secrets = (" in script
        assert "($envNames | index($name) | not)" in script
        assert "mv task-definition-clean.json task-definition.json" in script

    assert '--arg container "${{ steps.meta.outputs.container }}"' in deploy_prepare_script
    assert '--arg container "${{ needs.determine-context.outputs.migration_container }}"' in migration_prepare_script
