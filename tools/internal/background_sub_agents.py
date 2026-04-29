"""
Tools for background sub-agent communication.

- get_background_sub_agent_result: Poll terminal results for completed background tasks.
- check_sub_agent_status: Forked, read-only status summary of a running sub-agent.
- send_message_to_sub_agent: Inject a persistent message into a running sub-agent's conversation.
"""

from datetime import datetime, timezone
from typing import Any
import uuid

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.batch.job_store import get_results, get_status, validate_async_job_access
from framework.context.tool_context import get_tenant_id, get_user_id
from framework.database.base import AGENT_TEXT_PART_TYPE
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_STATUS_CHECK_SYSTEM_PROMPT = (
    "You are a sub-agent that has been working on a delegated task. Based on your "
    "work history below, provide a brief 1-3 sentence summary of:\n"
    "- What you have accomplished so far\n"
    "- What you are currently working on\n"
    "- What your next steps are\n\n"
    "Be concise. This summary is for the parent agent to understand your progress."
)

_STATUS_CHECK_MAX_PARTS = 15
_STATUS_CHECK_MODEL = "openai/gpt-5.4-mini"
_STATUS_CHECK_TEMPERATURE = 0.3


def _public_background_status(value: Any) -> str:
    status = str(value or "unknown")
    if status == "processing":
        return "running"
    return status


def _extract_job_config(job: dict[str, Any]) -> dict[str, Any]:
    """Extract the config dict from a batch job's metadata."""
    metadata = validate_async_job_access(job, get_user_id())
    config = metadata.get("config") if isinstance(metadata.get("config"), dict) else {}
    return config


def _build_status_context(parts: list[Any]) -> list[dict[str, str]]:
    """Convert recent conversation_parts into a compact message array for the status LLM."""
    messages: list[dict[str, str]] = []
    recent = parts[-_STATUS_CHECK_MAX_PARTS:] if len(parts) > _STATUS_CHECK_MAX_PARTS else parts
    for part in recent:
        pt = getattr(part, "part_type", None)
        content = getattr(part, "content", None) or ""
        tool_name = getattr(part, "tool_name", None)
        input_data = getattr(part, "input_data", None)
        output_data = getattr(part, "output_data", None)

        if pt == "user" and content:
            messages.append({"role": "user", "content": content})
        elif pt == AGENT_TEXT_PART_TYPE and content:
            if messages and messages[-1]["role"] == "assistant":
                messages[-1]["content"] += "\n\n" + content
            else:
                messages.append({"role": "assistant", "content": content})
        elif pt == "tool_request" and tool_name:
            brief_input = str(input_data)[:200] if isinstance(input_data, dict) else ""
            tool_text = f"[Called tool: {tool_name}] {brief_input}".strip()
            if messages and messages[-1]["role"] == "assistant":
                messages[-1]["content"] += "\n\n" + tool_text
            else:
                messages.append({"role": "assistant", "content": tool_text})
        elif pt == "tool_response" and tool_name:
            brief_output = ""
            if isinstance(output_data, dict):
                brief_output = str(output_data)[:300]
            elif isinstance(output_data, str):
                brief_output = output_data[:300]
            messages.append({"role": "user", "content": f"[Tool result: {tool_name}] {brief_output}".strip()})
    return messages


@tool(
    agent=MAIN_AGENT_NAME,
    label="Background Task Status",
    tags=["sub_agent", "background", "capability"],
    group="Agent Capabilities",
    icon="clock",
    description=("Check status for a non-blocking background task and optionally return its terminal output."),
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

    try:
        config = _extract_job_config(job)
    except (PermissionError, ValueError) as exc:
        raise ToolError(str(exc)) from exc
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


@tool(
    agent=MAIN_AGENT_NAME,
    label="Check Sub-agent Status",
    tags=["sub_agent", "background", "capability"],
    group="Agent Capabilities",
    icon="eye",
    description=(
        "Get a brief summary of what a running background sub-agent is currently doing. "
        "Uses a forked read-only process — does not interrupt the sub-agent. "
        "For completed tasks, use get_background_sub_agent_result instead."
    ),
)
async def check_sub_agent_status(task_id: str) -> dict[str, Any]:
    """
    Produce a concise progress summary for a background sub-agent.

    Reads the sub-agent's recent conversation parts and uses a one-shot LLM
    call to summarize progress. The sub-agent is completely unaware this
    happened — nothing is persisted and no turns are consumed.

    Args:
        task_id: Background task identifier returned by non-blocking sub-agent calls.
    """
    job = await get_status(task_id)
    if not job:
        raise ToolError(f"Background task not found: {task_id}")

    try:
        config = _extract_job_config(job)
    except (PermissionError, ValueError) as exc:
        raise ToolError(str(exc)) from exc

    raw_status = str(job.get("status") or "unknown")
    status = _public_background_status(raw_status)
    tool_name = config.get("tool_name")

    if raw_status == "queued":
        return {
            "task_id": task_id,
            "status": status,
            "tool_name": tool_name,
            "summary": "Task is queued, not started yet.",
        }
    if raw_status == "completed":
        return {"task_id": task_id, "status": status, "tool_name": tool_name, "summary": "Task finished."}
    if raw_status == "failed":
        return {
            "task_id": task_id,
            "status": status,
            "tool_name": tool_name,
            "summary": "Task failed.",
            "error": job.get("error"),
        }
    if raw_status == "cancelled":
        return {"task_id": task_id, "status": status, "tool_name": tool_name, "summary": "Task was cancelled."}

    conversation_id = config.get("conversation_id")
    tool_call_id = config.get("tool_call_id")
    if not conversation_id or not tool_call_id:
        return {
            "task_id": task_id,
            "status": status,
            "tool_name": tool_name,
            "summary": "Running (no conversation context available for detailed status).",
        }

    from framework.services.conversation_service import ConversationService

    parts = await ConversationService.get_conversation_parts(
        conversation_id,
        parent_call_id=tool_call_id,
    )
    if not parts:
        return {
            "task_id": task_id,
            "status": status,
            "tool_name": tool_name,
            "summary": "Running, but no activity recorded yet.",
        }

    context_messages = _build_status_context(parts)
    if not context_messages:
        return {
            "task_id": task_id,
            "status": status,
            "tool_name": tool_name,
            "summary": "Running, but no summarizable activity yet.",
        }

    from framework.llm.llm_protocol import LLMService
    from framework.services.service_registry import ServiceRegistry

    llm_service = ServiceRegistry.get("llm_service", LLMService)
    messages = [{"role": "system", "content": _STATUS_CHECK_SYSTEM_PROMPT}] + context_messages

    try:
        completion = await llm_service.create_chat_completion(
            messages=messages,
            model=_STATUS_CHECK_MODEL,
            temperature=_STATUS_CHECK_TEMPERATURE,
            stream=False,
            tenant_id=get_tenant_id(),
            model_use_case="status",
        )
        summary = ""
        if completion and completion.choices:
            summary = completion.choices[0].message.content or ""
    except Exception as exc:  # noqa: BLE001 — status check is best-effort
        logger.warning(f"Status check LLM call failed for task {task_id}: {exc}")
        agent_parts = [
            p for p in parts if getattr(p, "part_type", None) == AGENT_TEXT_PART_TYPE and getattr(p, "content", None)
        ]
        if agent_parts:
            summary = f"Running. Latest activity: {agent_parts[-1].content[:200]}"
        else:
            summary = "Running (status summary unavailable)."

    return {"task_id": task_id, "status": status, "tool_name": tool_name, "summary": summary.strip() or "Running."}


@tool(
    agent=MAIN_AGENT_NAME,
    label="Message Sub-agent",
    tags=["sub_agent", "background", "capability"],
    group="Agent Capabilities",
    icon="chat_bubble_left_right",
    description=(
        "Send a message to a running background sub-agent. The sub-agent will "
        "see it on its next turn and incorporate it into its work. The message "
        "is persisted as part of the sub-agent's conversation history."
    ),
)
async def send_message_to_sub_agent(task_id: str, message: str) -> dict[str, Any]:
    """
    Inject a persistent message into a running sub-agent's conversation.

    The message is written as a user part scoped to the sub-agent's execution.
    The sub-agent picks it up on its next turn boundary. If the sub-agent has
    already finished, the message will be included in its next invocation's
    conversation history.

    Args:
        task_id: Background task identifier for the target sub-agent.
        message: The message content to send to the sub-agent.
    """
    if not message or not message.strip():
        raise ToolError("Message cannot be empty.")
    message = message.strip()

    job = await get_status(task_id)
    if not job:
        raise ToolError(f"Background task not found: {task_id}")

    try:
        config = _extract_job_config(job)
    except (PermissionError, ValueError) as exc:
        raise ToolError(str(exc)) from exc

    raw_status = str(job.get("status") or "unknown")
    if raw_status not in {"queued", "processing"}:
        raise ToolError(f"Cannot message sub-agent: task is already {_public_background_status(raw_status)}.")

    conversation_id = config.get("conversation_id")
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        raise ToolError("Cannot message sub-agent: task has no conversation context.")
    conversation_id = conversation_id.strip()

    tool_call_id = config.get("tool_call_id")
    if not isinstance(tool_call_id, str) or not tool_call_id.strip():
        raise ToolError("Cannot message sub-agent: task has no execution context.")
    tool_call_id = tool_call_id.strip()

    root_call_id = config.get("root_call_id")
    if isinstance(root_call_id, str):
        root_call_id = root_call_id.strip() or None

    from framework.context.tool_context import get_agent_id
    from framework.database.base import ConversationPartData
    from framework.database.connection import get_database
    from framework.services.conversation_service import ConversationService
    from framework.utils.datetime_utils import utc_now_naive

    db = await get_database()

    source_agent_name: str | None = None
    parent_agent_id = get_agent_id()
    if parent_agent_id:
        parent_agent = await db.get_agent(parent_agent_id)
        if parent_agent:
            source_agent_name = parent_agent.name

    seq = await ConversationService.reserve_seq_block(conversation_id, block_size=1)

    part_id = f"inject_{uuid.uuid4().hex[:12]}"
    await db.create_conversation_part(
        ConversationPartData(
            id=part_id,
            conversation_id=conversation_id,
            part_type="user",
            seq=seq,
            content=message,
            parent_call_id=tool_call_id,
            root_call_id=root_call_id,
            started_at=utc_now_naive(),
            extra_metadata={
                "injected": True,
                "source": "parent_agent",
                "source_agent_name": source_agent_name,
            },
        )
    )

    return {
        "sent": True,
        "task_id": task_id,
        "note": (
            "Message queued. The sub-agent will see it on its next turn "
            "if still running, otherwise on its next invocation."
        ),
    }
