from typing import Any

from framework.artifacts import ArtifactBackendActionRoute, artifact
from framework.artifacts.state_models import AutomationArtifactState


@artifact(
    artifact_type="automation",
    label="Automation",
    icon="agentic-playbook",
    state_schema=AutomationArtifactState,
    backend_actions=("update", "launch", "pause", "resume", "delete", "run_now"),
    backend_action_routes={
        "update": ArtifactBackendActionRoute(method="POST", path="/artifacts/{artifact_id}/automation"),
        "launch": ArtifactBackendActionRoute(method="POST", path="/artifacts/{artifact_id}/automation/launch"),
        "pause": ArtifactBackendActionRoute(method="POST", path="/artifacts/{artifact_id}/automation/pause"),
        "resume": ArtifactBackendActionRoute(method="POST", path="/artifacts/{artifact_id}/automation/resume"),
        "delete": ArtifactBackendActionRoute(method="DELETE", path="/artifacts/{artifact_id}/automation"),
        "run_now": ArtifactBackendActionRoute(method="POST", path="/artifacts/{artifact_id}/automation/run-now"),
    },
    server_managed_state_keys=(
        "last_operation",
        "last_operation_at",
        "launched",
        "paused",
        "deleted",
        "sync_status",
        "last_error",
    ),
    server_managed_content_keys=(
        "journeyUuid",
        "name",
        "status",
        "metadata",
        "workflowType",
        "objectType",
        "triggers",
        "graphSummary",
        "route",
        "nextRun",
        "lastRun",
        "lastError",
        "activeVersion",
        "deleted",
    ),
    llm_authored=False,
    new_agent_order=10,
    supports_streaming=False,
    description="Snapshot of a scheduled or recurring workflow automation. Automation tools create and update it, return its ID, and leave presentation to the receiving agent.",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """Automation artifacts are created by backend tools, not by XML generation."""
    name = content.get("name") or "Untitled automation"
    status = content.get("status") or "Unknown"
    next_run = content.get("nextRun")
    last_error = content.get("lastError")
    subtitle = f"Status: {status}"
    if next_run:
        subtitle = f"{subtitle} · Next: {next_run}"
    if last_error:
        subtitle = f"{subtitle} · Last error: {last_error}"
    return {
        "title": name,
        "subtitle": subtitle,
        "journey_uuid": content.get("journeyUuid"),
        "status": status,
        "route": content.get("route"),
        "next_run": next_run,
        "last_run": content.get("lastRun"),
        "last_error": last_error,
    }
