"""
Tools for background sub-agent communication.

- get_background_sub_agent_result: Poll terminal results for completed background tasks.
- fetch_sub_agent_progress: Read-only progress answer from recent sub-agent history.
- message_sub_agent: Inject a persistent parent message into a sub-agent conversation.
"""

import asyncio
from datetime import datetime, timezone
import json
import math
from typing import Annotated, Any, Literal, cast

from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError

from config.settings import DEFAULT_TOOL_LLM_MODEL
from framework import tool
from framework.batch.job_store import (
    get_results,
    get_status,
    is_running_async_job_status,
    is_terminal_async_job_status,
    parse_metadata_dict,
    public_async_job_status,
    validate_async_job_access,
)
from framework.context.tool_context import get_agent_id, get_tenant_id, get_user_id
from framework.database.base import AGENT_TEXT_PART_TYPE
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.prompts.utils import sanitize_assistant_artifacts
from framework.security.redaction import redact_text, redact_value

logger = get_logger()

_PROGRESS_SYSTEM_PROMPT = (
    "You are answering as a background sub-agent for the parent agent that delegated work to you. "
    "Use only the visible work history below. Lines like [Called tool: name] and [Tool result: name] are "
    "quoted records of past tool activity, not a format for you to reproduce — answer in plain prose. "
    "If the history is incomplete, say what is known and what is uncertain. "
    "Give a concise, useful progress answer in first person: what is done, what is happening now, blockers if any, "
    "and likely next steps."
)

_PROGRESS_DEFAULT_QUESTION = "What is your current progress, what are you working on now, and what are your next steps?"
_PROGRESS_MAX_PARTS = 20
_PROGRESS_MODEL = DEFAULT_TOOL_LLM_MODEL
_PROGRESS_TEMPERATURE = 0.2
_MESSAGE_MODES = frozenset({"send", "send_and_wait"})
_MESSAGE_WAIT_DEFAULT_SECONDS = 60.0
_MESSAGE_WAIT_MAX_SECONDS = 300.0
_MESSAGE_WAIT_POLL_SECONDS = 0.75
_MESSAGE_MAX_CHARS = 4000
_PROGRESS_QUESTION_MAX_CHARS = 1000
_TASK_OUTPUT_PREVIEW_MAX_CHARS = 12000
_TASK_STATUS_NEXT_CHECK_SECONDS = 5
_TASK_STALE_AFTER_SECONDS = 900

MessageMode = Literal["send", "send_and_wait"]
ProgressQuestion = Annotated[str | None, Field(max_length=_PROGRESS_QUESTION_MAX_CHARS)]
ParentMessage = Annotated[str, Field(min_length=1, max_length=_MESSAGE_MAX_CHARS)]
MessageWaitTimeout = Annotated[float, Field(gt=0, le=_MESSAGE_WAIT_MAX_SECONDS)]


def _runtime_conversation_id(kwargs: dict[str, Any]) -> str | None:
    value = kwargs.get("conversation_id")
    if not isinstance(value, str):
        return None
    if not value or value != value.strip():
        raise ValueError("Current conversation context is invalid.")
    return value


def _extract_job_config(
    job: dict[str, Any],
    *,
    required_operation: str | None = None,
    current_conversation_id: str | None = None,
) -> dict[str, Any]:
    """Extract the config dict from a batch job's metadata."""
    metadata = validate_async_job_access(
        job,
        get_user_id(),
        required_operation=required_operation,
        expected_agent_id=get_agent_id(),
        expected_conversation_id=current_conversation_id,
    )
    config = dict(metadata.get("config")) if isinstance(metadata.get("config"), dict) else {}
    operation = metadata.get("operation")
    if isinstance(operation, str) and operation:
        config["operation"] = operation
    return config


def _elapsed_seconds_since(value: Any) -> int | None:
    if not isinstance(value, datetime):
        return None
    started_at = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    elapsed = (datetime.now(timezone.utc) - started_at.astimezone(timezone.utc)).total_seconds()
    return int(max(elapsed, 0))


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _heartbeat_age_seconds(job: dict[str, Any]) -> int | None:
    try:
        metadata = parse_metadata_dict(job.get("metadata"))
    except ValueError:
        metadata = None
    lease_at = metadata.get("processing_lease_at") if isinstance(metadata, dict) else None
    parsed = _parse_datetime(lease_at)
    if parsed is None:
        parsed = _parse_datetime(job.get("started_at") or job.get("created_at"))
    if parsed is None:
        return None
    elapsed = (datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds()
    return int(max(elapsed, 0))


def _build_progress_context(parts: list[Any]) -> list[dict[str, str]]:
    """Convert recent conversation_parts into a compact message array for the progress LLM."""
    messages: list[dict[str, str]] = []
    recent = parts[-_PROGRESS_MAX_PARTS:] if len(parts) > _PROGRESS_MAX_PARTS else parts
    for part in recent:
        pt = getattr(part, "part_type", None)
        content = getattr(part, "content", None)
        tool_name = getattr(part, "tool_name", None)
        input_data = getattr(part, "input_data", None)
        output_data = getattr(part, "output_data", None)

        if pt == "user" and content:
            messages.append({"role": "user", "content": content})
        elif pt == AGENT_TEXT_PART_TYPE and content:
            # Sub-agent text can carry leaked tool-call syntax; scrub it before
            # re-feeding the transcript to the progress LLM.
            text = sanitize_assistant_artifacts(content)
            if messages and messages[-1]["role"] == "assistant":
                messages[-1]["content"] += "\n\n" + text
            else:
                messages.append({"role": "assistant", "content": text})
        elif pt == "tool_request" and tool_name:
            brief_input = str(redact_value(input_data, max_depth=3, max_items=10, max_string=500))[:200]
            tool_text = f"[Called tool: {tool_name}] {brief_input}".strip()
            if messages and messages[-1]["role"] == "assistant":
                messages[-1]["content"] += "\n\n" + tool_text
            else:
                messages.append({"role": "assistant", "content": tool_text})
        elif pt == "tool_response" and tool_name:
            brief_output = str(redact_value(output_data, max_depth=3, max_items=10, max_string=500))[:300]
            messages.append({"role": "user", "content": f"[Tool result: {tool_name}] {brief_output}".strip()})
    return messages


def _require_message_mode(mode: str) -> MessageMode:
    if not isinstance(mode, str) or mode not in _MESSAGE_MODES:
        raise ToolError("mode must be 'send' or 'send_and_wait'.")
    return cast(MessageMode, mode)


def _validate_timeout_seconds(timeout_seconds: float | int | None) -> float:
    if timeout_seconds is None:
        return _MESSAGE_WAIT_DEFAULT_SECONDS
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
        raise ToolError("timeout_seconds must be a positive number.")
    timeout = float(timeout_seconds)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ToolError("timeout_seconds must be greater than zero.")
    if timeout > _MESSAGE_WAIT_MAX_SECONDS:
        raise ToolError(f"timeout_seconds cannot exceed {_MESSAGE_WAIT_MAX_SECONDS:g} seconds.")
    return timeout


def _progress_question_or_default(question: str | None) -> str:
    if not isinstance(question, str) or not question.strip():
        return _PROGRESS_DEFAULT_QUESTION
    stripped = question.strip()
    if len(stripped) > _PROGRESS_QUESTION_MAX_CHARS:
        raise ToolError(f"question cannot exceed {_PROGRESS_QUESTION_MAX_CHARS:,} characters.")
    return stripped


def _require_parent_message(message: str) -> str:
    if not isinstance(message, str) or not message.strip():
        raise ToolError("Message cannot be empty.")
    stripped = message.strip()
    if len(stripped) > _MESSAGE_MAX_CHARS:
        raise ToolError(f"Message cannot exceed {_MESSAGE_MAX_CHARS:,} characters.")
    return stripped


def _redacted_job_error(job: dict[str, Any]) -> str | None:
    error = job.get("error")
    if not isinstance(error, str) or not error.strip():
        return None
    return redact_text(error.strip())


def _task_follow_up_fields(raw_status: str) -> dict[str, Any]:
    if not is_running_async_job_status(raw_status):
        return {}
    return {
        "next_check_after_seconds": _TASK_STATUS_NEXT_CHECK_SECONDS,
        "stale_after_seconds": _TASK_STALE_AFTER_SECONDS,
    }


def _task_identity_fields(config: dict[str, Any]) -> dict[str, Any]:
    response: dict[str, Any] = {}
    for field_name in ("operation", "conversation_id", "root_call_id"):
        value = config.get(field_name)
        if isinstance(value, str) and value:
            response[field_name] = value
    return response


async def _execution_state_snapshot(config: dict[str, Any]) -> dict[str, Any] | None:
    conversation_id = config.get("conversation_id")
    tool_call_id = config.get("tool_call_id")
    if not isinstance(conversation_id, str) or not conversation_id:
        return None
    if not isinstance(tool_call_id, str) or not tool_call_id:
        return None

    try:
        from framework.database.connection import get_database

        db = await get_database()
        parts = [
            part for part in await db.get_parts_by_call_id(tool_call_id) if part.conversation_id == conversation_id
        ]
    except (RuntimeError, SQLAlchemyError) as exc:
        logger.warning(f"Failed to read execution state for background task {tool_call_id}: {exc}")
        return None

    if not parts:
        return None
    latest_part = max(parts, key=lambda part: part.seq)
    return {
        "part_id": latest_part.id,
        "part_type": latest_part.part_type,
        "status": latest_part.status,
        "seq": latest_part.seq,
        "started_at": latest_part.started_at.isoformat() if latest_part.started_at else None,
        "completed_at": latest_part.completed_at.isoformat() if latest_part.completed_at else None,
    }


def _bounded_terminal_output(output: Any) -> tuple[Any, bool]:
    try:
        serialized = json.dumps(output, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        serialized = str(output)
    if len(serialized) <= _TASK_OUTPUT_PREVIEW_MAX_CHARS:
        return output, False
    return {
        "truncated": True,
        "original_type": type(output).__name__,
        "preview": serialized[:_TASK_OUTPUT_PREVIEW_MAX_CHARS],
    }, True


async def _wait_for_sub_agent_reply(
    *,
    task_id: str,
    conversation_id: str,
    tool_call_id: str,
    after_seq: int,
    timeout_seconds: float,
) -> dict[str, Any] | None:
    """Wait for the next assistant text part in the sub-agent call scope."""
    from framework.services.conversation_service import ConversationService

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        parts = await ConversationService.get_conversation_parts(
            conversation_id,
            parent_call_id=tool_call_id,
            min_seq=after_seq,
        )
        for part in parts:
            if getattr(part, "part_type", None) == AGENT_TEXT_PART_TYPE and getattr(part, "content", None):
                return {
                    "part_id": part.id,
                    "seq": part.seq,
                    "content": part.content,
                    "completed_at": part.completed_at.isoformat() if part.completed_at else None,
                }

        job = await get_status(task_id)
        raw_status = str((job or {}).get("status") or "unknown")
        if is_terminal_async_job_status(raw_status):
            return None

        remaining = deadline - loop.time()
        if remaining <= 0:
            return None
        await asyncio.sleep(min(_MESSAGE_WAIT_POLL_SECONDS, remaining))


@tool(
    agent=["MainAgent"],
    label="Background Task Status",
    tags=["sub_agent", "background", "capability"],
    group="Agent Capabilities",
    icon="clock",
    description=("Check status for a non-blocking background task and optionally return its terminal output."),
)
async def get_background_sub_agent_result(
    task_id: str,
    include_output: bool = True,
    **kwargs: Any,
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
        config = _extract_job_config(job, current_conversation_id=_runtime_conversation_id(kwargs))
    except (PermissionError, ValueError) as exc:
        raise ToolError(str(exc)) from exc
    raw_status = str(job.get("status") or "unknown")
    status = public_async_job_status(raw_status)
    response: dict[str, Any] = {
        "task_id": task_id,
        "status": status,
        "ready": is_terminal_async_job_status(raw_status),
        "tool_call_id": config.get("tool_call_id"),
        "tool_name": config.get("tool_name"),
        "created_at": job.get("created_at").isoformat() if job.get("created_at") else None,
        "started_at": job.get("started_at").isoformat() if job.get("started_at") else None,
        "completed_at": job.get("completed_at").isoformat() if job.get("completed_at") else None,
        "error": _redacted_job_error(job),
    }
    response.update(_task_identity_fields(config))
    response.update(_task_follow_up_fields(raw_status))
    if is_running_async_job_status(raw_status):
        started_at = job.get("started_at") or job.get("created_at")
        elapsed = _elapsed_seconds_since(started_at)
        if elapsed is not None:
            response["running_for_seconds"] = elapsed
        heartbeat_age = _heartbeat_age_seconds(job)
        if heartbeat_age is not None:
            response["heartbeat_age_seconds"] = heartbeat_age
            response["stale"] = heartbeat_age > _TASK_STALE_AFTER_SECONDS
        execution_state = await _execution_state_snapshot(config)
        if execution_state is not None:
            response["execution_state"] = execution_state

    if include_output and is_terminal_async_job_status(raw_status):
        rows = await get_results(task_id, offset=0, limit=1)
        if rows:
            response["output"], response["output_truncated"] = _bounded_terminal_output(rows[0].get("result"))
            if not response.get("error") and isinstance(rows[0].get("error"), str):
                response["error"] = redact_text(rows[0]["error"])

    return response


@tool(
    agent=["MainAgent"],
    label="Fetch Sub-agent Progress",
    tags=["sub_agent", "background", "capability"],
    group="Agent Capabilities",
    icon="progress-circle-3-of-4",
    description=(
        "Ask a running background sub-agent for a read-only progress update. "
        "Uses a separate LLM pass over the sub-agent's recent history — it does not interrupt the sub-agent. "
        "For completed tasks, use get_background_sub_agent_result instead."
    ),
)
async def fetch_sub_agent_progress(task_id: str, question: ProgressQuestion = None, **kwargs: Any) -> dict[str, Any]:
    """
    Ask for a read-only progress answer from a background sub-agent.

    This is the non-interfering "/btw" path: it reads recent conversation
    parts and uses a one-shot LLM call to answer as the sub-agent. The
    running sub-agent is unaware this happened — nothing is persisted and no
    turns are consumed.

    Args:
        task_id: Background task identifier returned by non-blocking sub-agent calls.
        question: Optional specific progress question from the parent agent.
    """
    job = await get_status(task_id)
    if not job:
        raise ToolError(f"Background task not found: {task_id}")

    try:
        config = _extract_job_config(
            job,
            required_operation="sub_agent_async",
            current_conversation_id=_runtime_conversation_id(kwargs),
        )
    except (PermissionError, ValueError) as exc:
        raise ToolError(str(exc)) from exc

    raw_status = str(job.get("status") or "unknown")
    status = public_async_job_status(raw_status)
    tool_name = config.get("tool_name")
    prompt_question = _progress_question_or_default(question)
    response: dict[str, Any] = {
        "task_id": task_id,
        "status": status,
        "tool_name": tool_name,
        "question": prompt_question,
        "summary_mode": "llm",
    }
    response.update(_task_identity_fields(config))
    response.update(_task_follow_up_fields(raw_status))
    if is_running_async_job_status(raw_status):
        started_at = job.get("started_at") or job.get("created_at")
        elapsed = _elapsed_seconds_since(started_at)
        if elapsed is not None:
            response["running_for_seconds"] = elapsed
        heartbeat_age = _heartbeat_age_seconds(job)
        if heartbeat_age is not None:
            response["heartbeat_age_seconds"] = heartbeat_age
            response["stale"] = heartbeat_age > _TASK_STALE_AFTER_SECONDS
    if raw_status == "queued":
        response["summary"] = "I have not started yet. The background sub-agent task is still queued."
        response["summary_mode"] = "status"
        return response
    if is_terminal_async_job_status(raw_status):
        if raw_status == "completed":
            response["summary"] = (
                "The background sub-agent task has completed. Use get_background_sub_agent_result for the final output."
            )
        elif raw_status == "failed":
            response["error"] = _redacted_job_error(job)
            response["summary"] = "The background sub-agent task failed before a live progress answer was available."
        else:
            response["error"] = _redacted_job_error(job)
            response["summary"] = "The background sub-agent task was cancelled."
        response["summary_mode"] = "status"
        return response

    conversation_id = config.get("conversation_id")
    tool_call_id = config.get("tool_call_id")
    if not conversation_id or not tool_call_id:
        response["summary"] = "I do not have conversation context available for this background task."
        response["summary_mode"] = "unavailable"
        return response

    from framework.services.conversation_service import ConversationService

    parts = await ConversationService.get_conversation_parts(
        conversation_id,
        parent_call_id=tool_call_id,
    )
    execution_state = await _execution_state_snapshot(config)
    if execution_state is not None:
        response["execution_state"] = execution_state
    if not parts:
        response["summary"] = "I do not have recorded activity yet."
        response["summary_mode"] = "unavailable"
        return response

    context_messages = _build_progress_context(parts)
    if not context_messages:
        response["summary"] = "I do not have summarizable activity yet."
        response["summary_mode"] = "unavailable"
        return response

    from framework.llm.litellm_service import LiteLLMService
    from framework.services.service_registry import ServiceRegistry

    llm_service = ServiceRegistry.get("llm_service", LiteLLMService)
    messages = [
        {"role": "system", "content": _PROGRESS_SYSTEM_PROMPT},
        *context_messages,
        {"role": "user", "content": prompt_question},
    ]

    try:
        completion = await llm_service.create_chat_completion(
            messages=messages,
            model=_PROGRESS_MODEL,
            temperature=_PROGRESS_TEMPERATURE,
            stream=False,
            tenant_id=get_tenant_id(),
            model_use_case="status",
        )
        summary = ""
        if completion and completion.choices:
            summary = completion.choices[0].message.content or ""
    except Exception as exc:  # noqa: BLE001 — progress answer is best-effort
        logger.warning(f"Sub-agent progress LLM call failed for task {task_id}: {exc}")
        response["summary_mode"] = "fallback"
        agent_parts = [
            p for p in parts if getattr(p, "part_type", None) == AGENT_TEXT_PART_TYPE and getattr(p, "content", None)
        ]
        if agent_parts:
            summary = f"Running. Latest activity: {sanitize_assistant_artifacts(agent_parts[-1].content)[:200]}"
        else:
            summary = "Running (status summary unavailable)."

    # The progress answer is itself LLM-written text that flows back into the
    # parent agent's context — scrub it like any other historical assistant text.
    response["summary"] = sanitize_assistant_artifacts(summary.strip()) or "I am still working."
    return response


@tool(
    agent=["MainAgent"],
    label="Message Sub-agent",
    tags=["sub_agent", "background", "capability"],
    group="Agent Capabilities",
    icon="chat_bubble_left_right",
    description=(
        "Send a parent message to a running background sub-agent. The message is persisted as a new user turn "
        "in the sub-agent's conversation scope. Use mode='send' to return after the message is saved, or "
        "mode='send_and_wait' to wait for the next sub-agent reply."
    ),
)
async def message_sub_agent(
    task_id: str,
    message: ParentMessage,
    mode: MessageMode = "send",
    timeout_seconds: MessageWaitTimeout | None = None,
    continue_after_reply: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    Send a persistent parent message into a running sub-agent's conversation.

    The message is written as a user part scoped to the sub-agent's execution.
    The sub-agent picks it up on its next turn boundary; this does not interrupt
    an in-flight LLM call or tool call. By default, if the sub-agent answers the
    injected message, the framework gives it another turn to continue its
    original delegated task.

    Args:
        task_id: Background task identifier for the target sub-agent.
        message: The message content to send to the sub-agent.
        mode: "send" to return after the message is saved, or
            "send_and_wait" to wait for the next assistant message in the sub-agent scope.
        timeout_seconds: Optional wait timeout for mode="send_and_wait".
        continue_after_reply: Whether a reply to this message should be treated
            as an intermediate parent-message response rather than terminal task
            completion.
    """
    message = _require_parent_message(message)
    mode = _require_message_mode(mode)
    wait_timeout = _validate_timeout_seconds(timeout_seconds) if mode == "send_and_wait" else None

    job = await get_status(task_id)
    if not job:
        raise ToolError(f"Background task not found: {task_id}")

    try:
        config = _extract_job_config(
            job,
            required_operation="sub_agent_async",
            current_conversation_id=_runtime_conversation_id(kwargs),
        )
    except (PermissionError, ValueError) as exc:
        raise ToolError(str(exc)) from exc

    raw_status = str(job.get("status") or "unknown")
    if raw_status not in {"queued", "processing"}:
        raise ToolError(f"Cannot message sub-agent: task is already {public_async_job_status(raw_status)}.")

    conversation_id = config.get("conversation_id")
    if not isinstance(conversation_id, str) or not conversation_id or conversation_id != conversation_id.strip():
        raise ToolError("Cannot message sub-agent: task has no conversation context.")

    tool_call_id = config.get("tool_call_id")
    if not isinstance(tool_call_id, str) or not tool_call_id or tool_call_id != tool_call_id.strip():
        raise ToolError("Cannot message sub-agent: task has no execution context.")

    root_call_id = config.get("root_call_id")
    if root_call_id == "":
        root_call_id = None
    elif root_call_id is not None and (not isinstance(root_call_id, str) or root_call_id != root_call_id.strip()):
        raise ToolError("Cannot message sub-agent: task has invalid root execution context.")

    from framework.database.connection import get_database
    from framework.services.conversation_service import ConversationService

    db = await get_database()

    source_agent_name: str | None = None
    parent_agent_id = get_agent_id()
    if parent_agent_id:
        parent_agent = await db.get_agent(parent_agent_id)
        if parent_agent:
            source_agent_name = parent_agent.name

    injected_part = await ConversationService.add_parent_agent_message(
        conversation_id=conversation_id,
        content=message,
        parent_call_id=tool_call_id,
        root_call_id=root_call_id,
        source_agent_name=source_agent_name,
        message_mode=mode,
        continue_after_reply=continue_after_reply,
    )

    response: dict[str, Any] = {
        "sent": True,
        "task_id": task_id,
        "mode": mode,
        "delivery": "saved_for_next_turn",
        "injected_part_id": injected_part.id,
        "injected_seq": injected_part.seq,
        "continue_after_reply": continue_after_reply,
        "note": "Message saved. The sub-agent will see it at its next turn boundary if still running.",
    }
    if mode == "send_and_wait":
        reply = await _wait_for_sub_agent_reply(
            task_id=task_id,
            conversation_id=conversation_id,
            tool_call_id=tool_call_id,
            after_seq=injected_part.seq,
            timeout_seconds=wait_timeout or _MESSAGE_WAIT_DEFAULT_SECONDS,
        )
        response["reply_ready"] = reply is not None
        response["reply"] = reply
        if reply is None:
            response["note"] = (
                "Message saved, but no reply was observed before the task finished or the wait timed out. "
                "The sub-agent may still incorporate it if it reaches another turn."
            )
    return response
