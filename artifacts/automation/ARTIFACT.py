from typing import Any

from framework.artifacts import artifact
from framework.artifacts.state_models import AutomationArtifactState


@artifact(
    artifact_type="automation",
    label="Automation",
    icon="agentic-playbook",
    state_schema=AutomationArtifactState,
    backend_actions=("update", "launch", "pause", "resume", "delete", "run_now"),
    supports_streaming=False,
    description="Snapshot of a scheduled or recurring workflow automation. Created and managed by the automation tools rather than authored as XML; it appears automatically when an automation is created or updated.",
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
