"""Best-effort cancellation for workflow-backed goal continuations."""

from __future__ import annotations

from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.workflow_events import WorkflowEventWaitCancellation, require_workflow_event_provider
from agentflow_core.security.redaction import redact_text

logger = get_logger()


async def cancel_goal_external_wait(*, workflow_run_id: str, reason: str) -> None:
    """Cancel an extension-owned workflow run backing a goal continuation."""
    if not isinstance(workflow_run_id, str) or not workflow_run_id or workflow_run_id != workflow_run_id.strip():
        raise ValueError("workflow_run_id must be a non-empty exact string")
    if not isinstance(reason, str) or not reason or reason != reason.strip():
        raise ValueError("reason must be a non-empty exact string")

    await require_workflow_event_provider().cancel_external_wait(
        WorkflowEventWaitCancellation(workflow_run_id=workflow_run_id, reason=reason)
    )


async def cancel_goal_external_wait_best_effort(*, workflow_run_id: str | None, reason: str) -> None:
    """Try to cancel a workflow instance without hiding the primary goal state change."""
    if workflow_run_id is None:
        return
    try:
        await cancel_goal_external_wait(workflow_run_id=workflow_run_id, reason=reason)
    except Exception as exc:  # noqa: BLE001 - DB state is already authoritative; cancellation is compensating cleanup.
        logger.warning(
            f"Failed to cancel workflow instance for goal continuation: {redact_text(str(exc))}",
            exc_info=True,
            data={"workflow_run_id": workflow_run_id},
            event="goal.workflow.cancel_failed",
        )
