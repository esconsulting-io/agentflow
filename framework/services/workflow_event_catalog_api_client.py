"""Provider-backed access to the installation's workflow event catalog."""

from __future__ import annotations

from framework.extensions.workflow_events import require_workflow_event_provider


async def fetch_workflow_event_catalog(*, tool_name: str) -> dict[str, object]:
    """Fetch the catalog through the single configured workflow-event provider."""
    return await require_workflow_event_provider().fetch_event_catalog(tool_name=tool_name)
