"""Best-effort cancellation for workflow-backed goal continuations."""

from __future__ import annotations

from typing import Any

from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.utils.graphql_helper import execute_graphql

logger = get_logger()

_TOOL_NAME = "goal_runtime_primitive"

CANCEL_JOURNEY_INSTANCE_MUTATION = """
mutation CancelJourneyInstance($id: ID!, $reason: String) {
  cancelJourneyInstance(id: $id, reason: $reason) {
    uuid
    state
  }
}
"""


async def cancel_goal_workflow_instance(*, workflow_run_id: str, reason: str) -> dict[str, Any]:
    """Cancel a Syncly journey instance backing a goal continuation."""
    if not isinstance(workflow_run_id, str) or not workflow_run_id or workflow_run_id != workflow_run_id.strip():
        raise ValueError("workflow_run_id must be a non-empty exact string")
    if not isinstance(reason, str) or not reason or reason != reason.strip():
        raise ValueError("reason must be a non-empty exact string")

    result = await execute_graphql(
        "CancelJourneyInstance",
        CANCEL_JOURNEY_INSTANCE_MUTATION,
        {"id": workflow_run_id, "reason": reason},
        tool_name=_TOOL_NAME,
        prefer_internal_auth=True,
    )
    payload = result.get("cancelJourneyInstance") if isinstance(result, dict) else None
    if not isinstance(payload, dict):
        raise ToolError("Goal workflow cancellation response missing journey instance", tool_name=_TOOL_NAME)
    return payload


async def cancel_goal_workflow_instance_best_effort(*, workflow_run_id: str | None, reason: str) -> None:
    """Try to cancel a workflow instance without hiding the primary goal state change."""
    if workflow_run_id is None:
        return
    try:
        await cancel_goal_workflow_instance(workflow_run_id=workflow_run_id, reason=reason)
    except Exception as exc:  # noqa: BLE001 - DB state is already authoritative; cancellation is compensating cleanup.
        logger.warning(
            f"Failed to cancel workflow instance for goal continuation: {redact_text(str(exc))}",
            exc_info=True,
            data={"workflow_run_id": workflow_run_id},
        )
