"""Shared contract of the background sub-agent tools.

``message_sub_agent``, ``get_sub_agent_progress`` and ``stop_sub_agent`` act on
a background job the calling agent dispatched; ``message_parent`` acts on the
calling sub-agent's own job. All four resolve that job here, fail closed when
the runtime has no user, agent or conversation, and raise one error vocabulary:

- ``TASK_NOT_FOUND``: no such task in the caller's scope. Other users', agents'
  and conversations' tasks read the same, so the error is no existence oracle;
  it lists the caller's own runnable tasks instead.
- ``TASK_NOT_RUNNING``: a write to a task that already finished.
- ``NOT_BACKGROUND_SUB_AGENT``: ``message_parent`` outside a background run.
- ``CANCELLATION_UNAVAILABLE``: a stop that could not be delivered.
- ``MISSING_CONTEXT``: no authenticated user, agent or conversation.

Every code is non-retryable within a turn and is logged as ``<tool>.rejected``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, NoReturn

from framework.batch.job_store import (
    get_status,
    is_running_async_job_status,
    list_runnable_sub_agent_jobs,
    public_async_job_status,
    sub_agent_async_job_id,
    validate_async_job_access,
)
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.tools.runtime_context import ToolRuntimeContext

logger = get_logger()

TASK_NOT_FOUND = "TASK_NOT_FOUND"
TASK_NOT_RUNNING = "TASK_NOT_RUNNING"
NOT_BACKGROUND_SUB_AGENT = "NOT_BACKGROUND_SUB_AGENT"
CANCELLATION_UNAVAILABLE = "CANCELLATION_UNAVAILABLE"
MISSING_CONTEXT = "MISSING_CONTEXT"
VALIDATION_ERROR = "VALIDATION_ERROR"

# Keep the not-found catalog small enough for the standard error envelope;
# ``available_tasks_total`` and ``available_tasks_truncated`` expose the tail.
AVAILABLE_TASK_LIMIT = 5
_SUB_AGENT_OPERATION = "sub_agent_async"


def raise_task_error(
    tool_name: str,
    error_type: str,
    message: str,
    *,
    task_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> NoReturn:
    """Log ``<tool>.rejected`` and raise the non-retryable, redacted tool error."""
    logger.info(
        f"{tool_name} rejected: {error_type}",
        event=f"{tool_name}.rejected",
        data={"error_type": error_type, "task_id": task_id},
    )
    raise ToolError(
        redact_text(message),
        tool_name=tool_name,
        error_type=error_type,
        is_retryable=False,
        details=details,
    )


@dataclass(frozen=True)
class RuntimeScope:
    """The authenticated caller a background-task tool acts for."""

    user_id: str
    tenant_id: str
    agent_id: str
    conversation_id: str


@dataclass(frozen=True)
class SubAgentJob:
    """A background sub-agent job the caller is authorized to act on."""

    task_id: str
    raw_status: str
    job: dict[str, Any]
    conversation_id: str
    tool_call_id: str
    tool_name: str
    root_call_id: str | None

    @property
    def status(self) -> str:
        return public_async_job_status(self.raw_status)

    @property
    def is_running(self) -> bool:
        return is_running_async_job_status(self.raw_status)


def require_runtime_scope(runtime: ToolRuntimeContext, tool_name: str) -> RuntimeScope:
    """The runtime's user, tenant, agent and conversation; ``MISSING_CONTEXT`` when any is absent."""
    user_id = runtime.identity.user_id
    tenant_id = runtime.identity.tenant_id
    agent_id = runtime.identity.agent_id
    conversation_id = runtime.conversation.conversation_id
    if not user_id or not tenant_id or not agent_id or not conversation_id:
        raise_task_error(
            tool_name,
            MISSING_CONTEXT,
            f"{tool_name} requires an authenticated user, agent and conversation.",
        )
    return RuntimeScope(user_id=user_id, tenant_id=tenant_id, agent_id=agent_id, conversation_id=conversation_id)


def _sub_agent_job(task_id: str, job: dict[str, Any], config: dict[str, Any]) -> SubAgentJob:
    root_call_id = config.get("root_call_id")
    return SubAgentJob(
        task_id=task_id,
        raw_status=str(job["status"]),
        job=job,
        conversation_id=config["conversation_id"],
        tool_call_id=config["tool_call_id"],
        tool_name=config["tool_name"],
        root_call_id=root_call_id if isinstance(root_call_id, str) and root_call_id else None,
    )


async def raise_task_not_found(tool_name: str, task_id: str, scope: RuntimeScope) -> NoReturn:
    """``TASK_NOT_FOUND`` listing the caller's runnable tasks in this conversation (one bounded query)."""
    available, total = await list_runnable_sub_agent_jobs(
        user_id=scope.user_id,
        tenant_id=scope.tenant_id,
        conversation_id=scope.conversation_id,
        agent_id=scope.agent_id,
        limit=AVAILABLE_TASK_LIMIT,
    )
    available.sort(key=lambda entry: entry["task_id"])
    truncated = total > len(available)
    if available:
        listed = ", ".join(
            f"{entry['task_id']} ({entry['tool_name']})" if entry.get("tool_name") else entry["task_id"]
            for entry in available
        )
        shown = f" (showing {len(available)} of {total})" if truncated else ""
        catalog = f"Your runnable tasks in this conversation{shown}: {listed}."
    else:
        catalog = "You have no queued or running background tasks in this conversation."
    raise_task_error(
        tool_name,
        TASK_NOT_FOUND,
        f"Background task not found: {task_id!r}. Pass the exact task_id from the delegation result, not an "
        f"agent name. {catalog}",
        task_id=task_id,
        details={
            "requested_task_id": task_id,
            "available_tasks": available,
            "available_tasks_total": total,
            "available_tasks_truncated": truncated,
        },
    )


async def load_owned_sub_agent_job(task_id: str, runtime: ToolRuntimeContext, *, tool_name: str) -> SubAgentJob:
    """Resolve a background sub-agent job the calling agent dispatched in this conversation.

    A missing job and a job owned by another user, agent or conversation both
    raise ``TASK_NOT_FOUND``.
    """
    scope = require_runtime_scope(runtime, tool_name)
    job = await get_status(task_id)
    if job is None or job.get("created_by_user_id") != scope.user_id:
        await raise_task_not_found(tool_name, task_id, scope)
    try:
        metadata = validate_async_job_access(
            job,
            scope.user_id,
            required_operation=_SUB_AGENT_OPERATION,
            expected_agent_id=scope.agent_id,
            expected_conversation_id=scope.conversation_id,
            required_config_fields=("agent_id", "conversation_id", "tool_call_id", "tool_name"),
        )
    except (PermissionError, ValueError):
        await raise_task_not_found(tool_name, task_id, scope)
    return _sub_agent_job(task_id, job, metadata["config"])


async def load_own_background_job(runtime: ToolRuntimeContext, *, tool_name: str) -> SubAgentJob:
    """Resolve the calling sub-agent's own background job (``message_parent``).

    The runtime carries the job id only in a background delegated run, and it
    must match the job id derived from the sub-agent's own execution call id.
    """
    task_id = runtime.execution.background_task_id
    child_call_id = runtime.execution.parent_call_id
    if task_id is None or child_call_id is None or sub_agent_async_job_id(child_call_id) != task_id:
        raise_task_error(
            tool_name,
            NOT_BACKGROUND_SUB_AGENT,
            f"{tool_name} only works in a background sub-agent. You are running blocking or as the root agent: "
            "put this in your final answer instead.",
        )
    user_id = runtime.identity.user_id
    conversation_id = runtime.conversation.conversation_id
    if not user_id or not conversation_id:
        raise_task_error(
            tool_name,
            MISSING_CONTEXT,
            f"{tool_name} requires an authenticated user, agent and conversation.",
            task_id=task_id,
        )
    not_found_message = (
        f"Your background task record was not found: {task_id!r}. Nothing was sent; put anything the parent "
        "needs in your final answer."
    )
    job = await get_status(task_id)
    if job is None or job.get("created_by_user_id") != user_id:
        raise_task_error(tool_name, TASK_NOT_FOUND, not_found_message, task_id=task_id)
    try:
        metadata = validate_async_job_access(
            job,
            user_id,
            required_operation=_SUB_AGENT_OPERATION,
            expected_conversation_id=conversation_id,
            required_config_fields=("conversation_id", "tool_call_id", "tool_name"),
        )
    except (PermissionError, ValueError):
        raise_task_error(tool_name, TASK_NOT_FOUND, not_found_message, task_id=task_id)
    config = metadata["config"]
    if config["tool_call_id"] != child_call_id:
        raise_task_error(tool_name, TASK_NOT_FOUND, not_found_message, task_id=task_id)
    return _sub_agent_job(task_id, job, config)
