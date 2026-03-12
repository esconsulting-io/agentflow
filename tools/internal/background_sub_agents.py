"""
Tools for retrieving background async execution results.
"""

from datetime import datetime, timezone
from typing import Any

from framework import tool
from framework.batch.job_store import get_results, get_status
from framework.context.tool_context import get_user_id
from framework.exceptions import ToolError


def _public_background_status(value: Any) -> str:
    status = str(value or "unknown")
    if status == "processing":
        return "running"
    return status


def _validate_background_job(job: dict[str, Any], current_user_id: str | None) -> dict[str, Any]:
    metadata = job.get("metadata")
    if isinstance(metadata, str):
        import json

        metadata = json.loads(metadata)
    if not isinstance(metadata, dict):
        raise ToolError("Job metadata is missing or invalid.")

    operation = metadata.get("operation")
    if operation not in {"sub_agent_async", "tool_async"}:
        raise ToolError(f"Job is not a supported background async run (operation={operation!r}).")

    owner_id = job.get("created_by_user_id")
    if current_user_id and owner_id and owner_id != current_user_id:
        raise ToolError("Background task does not belong to the current user.")
    return metadata


@tool(
    agent="MainAgent",
    label="Background Task Status",
    tags=["sub_agent", "background", "capability"],
    group="Agent Capabilities",
    icon="clock",
    description=(
        "Check status for a non-blocking background task and optionally return "
        "its terminal output."
    ),
)
async def get_background_sub_agent_result(
    task_id: str,
    include_output: bool = True,
) -> dict[str, Any]:
    """
    Retrieve status and optional output for a background async task.

    Use this to poll non-blocking sub-agent/tool runs after receiving a
    `task_id` from an async/background invocation.

    Args:
        task_id: Background task identifier returned by non-blocking tool/sub-agent calls.
        include_output: Whether to include terminal output payload when available.

    Returns:
        Structured task status with output/error when terminal.
    """
    job = await get_status(task_id)
    if not job:
        raise ToolError(f"Background task not found: {task_id}")

    metadata = _validate_background_job(job, get_user_id())
    config = metadata.get("config") if isinstance(metadata.get("config"), dict) else {}
    raw_status = str(job.get("status") or "unknown")
    status = _public_background_status(raw_status)
    response: dict[str, Any] = {
        "task_id": task_id,
        "status": status,
        "ready": raw_status in {"completed", "failed", "cancelled"},
        "tool_call_id": config.get("tool_call_id"),
        "tool_name": config.get("tool_name"),
        "created_at": job.get("created_at").isoformat() if job.get("created_at") else None,
        "started_at": job.get("started_at").isoformat() if job.get("started_at") else None,
        "completed_at": job.get("completed_at").isoformat() if job.get("completed_at") else None,
        "error": job.get("error"),
    }
    if raw_status in {"queued", "processing"}:
        started_at = job.get("started_at") or job.get("created_at")
        if started_at:
            elapsed = (datetime.now(timezone.utc) - started_at).total_seconds()
            response["running_for_seconds"] = int(max(elapsed, 0))
            response["stale"] = elapsed > 900

    if include_output and raw_status in {"completed", "failed", "cancelled"}:
        rows = await get_results(task_id, offset=0, limit=1)
        if rows:
            response["output"] = rows[0].get("result")
            if not response.get("error"):
                response["error"] = rows[0].get("error")

    return response


