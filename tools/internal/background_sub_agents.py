"""
Tools for background sub-agent communication.

- get_sub_agent_progress: Read-only progress answer from recent sub-agent history.
- message_sub_agent: Inject a persistent parent message into a sub-agent conversation (parent → child).
- message_parent: A running non-blocking sub-agent sends a message to its parent (child → parent).
- stop_sub_agent: Cancel a running or queued non-blocking sub-agent (parent → child).

Background task completion is delivered by a pushed root-agent follow-up turn
(framework/batch/processor.py -> framework/services/root_agent_follow_up_service.py),
so there is no terminal-result poll tool.
"""

import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
import math
from typing import Annotated, Any, Literal, cast

from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError

from config.settings import DEFAULT_TOOL_LLM_MODEL
from framework import ToolRuntimeContext, tool
from framework.batch.job_store import (
    get_status,
    increment_child_message_wake_count,
    is_running_async_job_status,
    is_terminal_async_job_status,
    list_runnable_sub_agent_jobs,
    mark_cancelled,
    public_async_job_status,
    sub_agent_async_job_id,
    validate_async_job_access,
)
from framework.batch.wake_throttle import (
    conversation_wake_budget,
    increment_conversation_wake_count,
)
from framework.cancellation import cancel_call, queue_call_cancellation
from framework.context.tool_context import get_agent_id, get_tenant_id, get_user_id
from framework.database.base import AGENT_TEXT_PART_TYPE
from framework.exceptions import ToolError
from framework.llm.model_registry import background_reasoning_for_model
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import CONSUMED_REPLY_SEQ_KEY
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
_PARENT_MESSAGE_MODES = frozenset({"send_and_continue", "send_and_wait"})
_MESSAGE_WAIT_DEFAULT_SECONDS = 60.0
_MESSAGE_WAIT_MAX_SECONDS = 300.0
_MESSAGE_WAIT_POLL_SECONDS = 0.75
_MESSAGE_MAX_CHARS = 4000
_PROGRESS_QUESTION_MAX_CHARS = 1000
# Keep the structured error catalog small enough for the standard error envelope;
# ``available_tasks_total`` and ``available_tasks_truncated`` expose the omitted tail.
_MESSAGE_SUB_AGENT_AVAILABLE_TASK_LIMIT = 5
_TASK_STATUS_NEXT_CHECK_SECONDS = 5
_TASK_STALE_AFTER_SECONDS = 900
# Per-delegation cap on how many times a running child may wake its parent.
# Free-form child↔parent exchange can otherwise ping-pong forever (child wakes
# parent -> parent messages child -> child wakes parent -> ...). When the cap is
# hit the message is still persisted in the child's scope, but the parent is not
# woken again and the truncation is logged (no silent drop).
_CHILD_MESSAGE_WAKE_BUDGET = 12
_STOP_REASON = "Stopped by parent agent"
# The UI run-stop confirm loop: up to 4 reads, 0.25 s apart.
_STOP_CONFIRM_ATTEMPTS = 4
_STOP_CONFIRM_POLL_SECONDS = 0.25

MessageMode = Literal["send", "send_and_wait"]
ParentMessageMode = Literal["send_and_continue", "send_and_wait"]
ProgressQuestion = Annotated[str | None, Field(max_length=_PROGRESS_QUESTION_MAX_CHARS)]
ParentMessage = Annotated[str, Field(min_length=1, max_length=_MESSAGE_MAX_CHARS)]
MessageWaitTimeout = Annotated[float, Field(gt=0, le=_MESSAGE_WAIT_MAX_SECONDS)]
BackgroundTaskId = Annotated[
    str,
    Field(description="The task_id returned by the delegation tool result."),
]


def _runtime_conversation_id(runtime: ToolRuntimeContext) -> str | None:
    value = runtime.conversation.conversation_id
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
    child_access: bool = False,
) -> dict[str, Any]:
    """Extract the config dict from a batch job's metadata.

    Parent-side callers (``message_sub_agent``, ``stop_sub_agent``,
    ``get_sub_agent_progress``) own the job and must match its
    ``config.agent_id``, so ``get_agent_id()`` is passed as ``expected_agent_id``.

    The child-side caller (``message_parent``) is the running sub-agent itself,
    whose agent id is *not* the job's ``config.agent_id`` (that is the parent
    that delegated it). It proves ownership instead by deriving the job id from
    its own execution call_id (``sub_agent_async_job_id``); with
    ``child_access=True`` the agent-id equality check is skipped while the
    conversation + operation checks still apply.
    """
    metadata = validate_async_job_access(
        job,
        get_user_id(),
        required_operation=required_operation,
        expected_agent_id=None if child_access else get_agent_id(),
        expected_conversation_id=current_conversation_id,
        required_config_fields=(
            ("conversation_id", "tool_call_id", "tool_name")
            if child_access
            else ("agent_id", "conversation_id", "tool_call_id", "tool_name")
        )
        if required_operation == "sub_agent_async"
        else (),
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
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _heartbeat_age_seconds(job: dict[str, Any]) -> int | None:
    timestamp = (
        job.get("heartbeat_at") if job.get("status") == "processing" else job.get("started_at") or job.get("created_at")
    )
    parsed = _parse_datetime(timestamp)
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


def _require_parent_message_mode(mode: str) -> ParentMessageMode:
    if not isinstance(mode, str) or mode not in _PARENT_MESSAGE_MODES:
        raise ToolError("mode must be 'send_and_continue' or 'send_and_wait'.")
    return cast(ParentMessageMode, mode)


def _require_child_execution_call_id(runtime: ToolRuntimeContext) -> str:
    """The running child's own execution call_id (the sub-agent's tool_call_id).

    A tool's runtime ``call_id`` is the tool call's own id and
    ``parent_call_id`` is the calling agent's execution call id. So when
    a sub-agent invokes ``message_parent``, the sub-agent's execution call_id —
    the scope its run loop polls for injections and the id the background job is
    keyed on (``sub_agent_async_job_id``) — arrives as ``parent_call_id``, not
    ``call_id``. That is the id this tool must use to resolve its job and scope.
    """
    value = runtime.execution.parent_call_id
    if not isinstance(value, str) or not value or value != value.strip():
        raise ToolError("This tool can only be called from inside a running sub-agent execution.")
    return value


def _require_runtime_conversation_id(runtime: ToolRuntimeContext) -> str:
    value = runtime.conversation.conversation_id
    if not isinstance(value, str) or not value or value != value.strip():
        raise ToolError("This tool requires an active conversation context.")
    return value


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


def _matches_reply_part(part: Any) -> bool:
    """Next assistant text part — the sub-agent's reply to a parent message.

    The sub-agent's own ``message_parent`` interim message is also persisted as
    an ``agent_text`` part in the same scope (``message_kind ==
    'child_agent_message'``); it is a child→parent message, not the sub-agent's
    turn reply, so a parent waiting for a reply must skip it.
    """
    if getattr(part, "part_type", None) != AGENT_TEXT_PART_TYPE or not getattr(part, "content", None):
        return False
    metadata = getattr(part, "extra_metadata", None)
    return not (isinstance(metadata, dict) and metadata.get("message_kind") == "child_agent_message")


def _matches_parent_reply_part(part: Any) -> bool:
    """Next injected parent-agent user part — the parent's reply to a child message."""
    if getattr(part, "part_type", None) != "user" or not getattr(part, "content", None):
        return False
    metadata = getattr(part, "extra_metadata", None)
    return isinstance(metadata, dict) and metadata.get("message_kind") == "parent_agent_message"


async def _wait_for_scoped_reply(
    *,
    task_id: str,
    conversation_id: str,
    scope_call_id: str,
    after_seq: int,
    timeout_seconds: float,
    part_types: frozenset[str],
    matches: Callable[[Any], bool],
) -> dict[str, Any] | None:
    """Poll a call scope for the next part the parent/child is waiting on.

    Shared by both directions: the parent waits on the sub-agent's assistant
    reply (``_matches_reply_part``); a child waits on the parent's injected
    reply (``_matches_parent_reply_part``). Both poll the same call scope
    (``parent_call_id == scope_call_id``) for parts newer than ``after_seq`` and
    give up once the job is terminal or the deadline elapses.
    """
    from framework.services.conversation_service import ConversationService

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        parts = await ConversationService.get_conversation_parts(
            conversation_id,
            parent_call_id=scope_call_id,
            min_seq=after_seq,
            part_types=part_types,
        )
        for part in parts:
            if matches(part):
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


async def _parent_wake_turn_ran(*, job_id: str, seq: int) -> bool:
    """Whether the parent's interim-message wake turn actually ran.

    ``wake_parent_with_child_message`` persists a deterministic root-scope seed
    part before running the parent turn, so its presence means the parent was
    woken and ran; its absence means the wake has not run yet. Lets a timed-out
    ``send_and_wait`` child distinguish "parent ran but chose not to reply" from
    "wake never ran" instead of silently guessing.
    """
    from framework.batch.processor import child_message_wake_seed_part_id
    from framework.database.connection import get_database

    seed_part_id = child_message_wake_seed_part_id(job_id, seq)
    db = await get_database()
    seed_part = await db.get_conversation_part(seed_part_id)
    return seed_part is not None


@tool(
    name="get_sub_agent_progress",
    label="Get Sub-agent Progress",
    requires_sub_agents=True,
    tags=["sub_agent", "background", "capability"],
    group="Agent Capabilities",
    icon="progress-circle-3-of-4",
    description=(
        "Ask a running background sub-agent for a read-only progress update. "
        "Uses a separate LLM pass over the sub-agent's recent history — it does not interrupt the sub-agent. "
        "Completed tasks deliver their result via a pushed follow-up turn; do not poll for completion."
    ),
)
async def get_sub_agent_progress(
    task_id: BackgroundTaskId,
    question: ProgressQuestion = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """
    Ask for a read-only progress answer from a background sub-agent.

    This is the non-interfering "/btw" path: it reads recent conversation
    parts and uses a one-shot LLM call to answer as the sub-agent. The
    running sub-agent is unaware this happened: no message is injected into its
    scope and none of its turns are consumed. The parent tool call and returned
    progress result are persisted through the normal tool-execution path.

    Args:
        task_id: The task_id returned by the delegation tool result.
        question: Optional specific progress question from the parent agent.
    """
    job = await get_status(task_id)
    if not job:
        raise ToolError(f"Background task not found: {task_id}")

    try:
        config = _extract_job_config(
            job,
            required_operation="sub_agent_async",
            current_conversation_id=_runtime_conversation_id(runtime),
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
        response["summary"] = "The background sub-agent has not started yet. The task is still queued."
        response["summary_mode"] = "status"
        return response
    if is_terminal_async_job_status(raw_status):
        if raw_status == "completed":
            response["summary"] = (
                "The background sub-agent task has completed. Its result is delivered automatically by a pushed "
                "follow-up turn — no further action is needed to retrieve it."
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
        response["summary"] = "The background sub-agent has no conversation context available for this task."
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
        response["summary"] = "The background sub-agent has no recorded activity yet."
        response["summary_mode"] = "unavailable"
        return response

    context_messages = _build_progress_context(parts)
    if not context_messages:
        response["summary"] = "The background sub-agent has no summarizable activity yet."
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
            # Pin background reasoning explicitly: this helper must never inherit a
            # chat-path reasoning default, whose change would silently move its
            # cost and latency budget.
            reasoning=background_reasoning_for_model(_PROGRESS_MODEL),
            tenant_id=get_tenant_id(),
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
    response["summary"] = sanitize_assistant_artifacts(summary.strip()) or "The background sub-agent is still working."
    return response


@tool(
    label="Message Sub-agent",
    requires_sub_agents=True,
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
    task_id: BackgroundTaskId,
    message: ParentMessage,
    mode: MessageMode = "send",
    timeout_seconds: MessageWaitTimeout | None = None,
    continue_after_reply: bool = True,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """
    Send a persistent parent message into a running sub-agent's conversation.

    The message is written as a user part scoped to the sub-agent's execution.
    The sub-agent picks it up on its next turn boundary; this does not interrupt
    an in-flight LLM call or tool call. By default, if the sub-agent answers the
    injected message, the framework gives it another turn to continue its
    original delegated task.

    Args:
        task_id: The task_id returned by the delegation tool result.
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
        # Agents commonly pass a sub-agent display label (e.g. "Research Agent") as the
        # task_id. The lookup MUST fail exactly — no fuzzy match or alias resolution —
        # but the error contract needs to give the model the exact ids it can pass so
        # it can self-correct instead of retrying the same wrong label. Enumerate the
        # runnable set scoped to this parent+conversation from the authoritative
        # batch_jobs catalog and surface it as machine-readable details.
        current_conversation_id = _runtime_conversation_id(runtime)
        parent_agent_id = runtime.identity.agent_id
        current_user_id = runtime.identity.user_id
        current_tenant_id = runtime.identity.tenant_id
        available: list[dict[str, str]] = []
        available_total = 0
        if (
            isinstance(current_conversation_id, str)
            and current_conversation_id
            and isinstance(parent_agent_id, str)
            and parent_agent_id
            and isinstance(current_user_id, str)
            and current_user_id
            and isinstance(current_tenant_id, str)
            and current_tenant_id
        ):
            available, available_total = await list_runnable_sub_agent_jobs(
                user_id=current_user_id,
                tenant_id=current_tenant_id,
                conversation_id=current_conversation_id,
                agent_id=parent_agent_id,
                limit=_MESSAGE_SUB_AGENT_AVAILABLE_TASK_LIMIT,
            )
            available.sort(key=lambda entry: entry["task_id"])
        available_truncated = available_total > len(available)
        if available:
            listed = ", ".join(
                f"{entry['task_id']} ({entry['tool_name']})" if entry.get("tool_name") else entry["task_id"]
                for entry in available
            )
            catalog_scope = f"showing {len(available)} of {available_total}" if available_truncated else "showing all"
            not_found_message = (
                f"Background task not found: {task_id!r}. Pass the exact task_id string returned by "
                f"the delegation tool result, not a display label. Runnable sub-agent tasks in this "
                f"conversation ({catalog_scope}): {listed}."
            )
        else:
            not_found_message = (
                f"Background task not found: {task_id!r}. Pass the exact task_id string returned by "
                f"the delegation tool result, not a display label. No runnable sub-agent tasks exist "
                f"in this conversation right now."
            )
        raise ToolError(
            not_found_message,
            tool_name="message_sub_agent",
            error_type="VALIDATION_ERROR",
            details={
                "requested_task_id": task_id,
                "available_tasks": available,
                "available_tasks_total": available_total,
                "available_tasks_truncated": available_truncated,
            },
        )

    try:
        config = _extract_job_config(
            job,
            required_operation="sub_agent_async",
            current_conversation_id=_runtime_conversation_id(runtime),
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
        reply = await _wait_for_scoped_reply(
            task_id=task_id,
            conversation_id=conversation_id,
            scope_call_id=tool_call_id,
            after_seq=injected_part.seq,
            timeout_seconds=wait_timeout or _MESSAGE_WAIT_DEFAULT_SECONDS,
            part_types=frozenset({AGENT_TEXT_PART_TYPE}),
            matches=_matches_reply_part,
        )
        response["reply_ready"] = reply is not None
        response["reply"] = reply
        if reply is None:
            response["note"] = (
                "Message saved, but no reply was observed before the task finished or the wait timed out. "
                "The sub-agent may still incorporate it if it reaches another turn."
            )
    return response


async def _persist_child_message_in_scope(
    *,
    conversation_id: str,
    child_call_id: str,
    root_call_id: str | None,
    sub_agent_name: str | None,
    message: str,
    mode: ParentMessageMode,
    seq: int,
    session: Any,
) -> Any:
    """Persist the child→parent message inside the child's own execution scope.

    Scoped under ``parent_call_id == child_call_id`` so it nests in that
    sub-agent's container transcript and never appears in the root timeline
    (root timeline parts have ``parent_call_id`` None). The separate root-scope
    ``ui_hidden`` wake seed carries the same words to the parent.
    """
    from framework.services.execution_service import ExecutionService

    return await ExecutionService.record_agent_text_segment(
        conversation_id=conversation_id,
        call_id=child_call_id,
        parent_call_id=child_call_id,
        root_call_id=root_call_id,
        content=message,
        seq=seq,
        status="completed",
        extra_metadata={
            "message_kind": "child_agent_message",
            "source": "sub_agent",
            "message_direction": "to_parent",
            "message_mode": mode,
            "sub_agent_name": sub_agent_name,
        },
        session=session,
    )


@tool(
    label="Message Parent Agent",
    requires_background_run=True,
    tags=["sub_agent", "background", "capability"],
    group="Agent Capabilities",
    icon="chat_bubble_left_right",
    description=(
        "Send a message from this running background sub-agent to the parent agent that delegated the work. "
        "Use mode='send_and_continue' to notify the parent and keep working, or mode='send_and_wait' to ask a "
        "question and block until the parent replies."
    ),
)
async def message_parent(
    message: ParentMessage,
    mode: ParentMessageMode = "send_and_continue",
    timeout_seconds: MessageWaitTimeout | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """
    Send a message from a running non-blocking sub-agent to its parent agent.

    The message is persisted in this sub-agent's own conversation scope (so it
    renders inside this task's container transcript) and a hidden root-agent
    follow-up turn wakes the parent so it can read and respond. The parent
    replies via message_sub_agent, which this sub-agent picks up at its next
    turn boundary.

    Args:
        message: The message content to send to the parent agent.
        mode: "send_and_continue" to wake the parent and keep working, or
            "send_and_wait" to block until the parent replies and return the reply.
        timeout_seconds: Optional wait timeout for mode="send_and_wait".
    """
    message = _require_parent_message(message)
    mode = _require_parent_message_mode(mode)
    wait_timeout = _validate_timeout_seconds(timeout_seconds) if mode == "send_and_wait" else None

    child_call_id = _require_child_execution_call_id(runtime)
    conversation_id = _require_runtime_conversation_id(runtime)
    root_call_id = runtime.execution.root_call_id
    if root_call_id is not None and (not isinstance(root_call_id, str) or root_call_id != root_call_id.strip()):
        raise ToolError("This tool requires a valid root execution context.")

    job_id = sub_agent_async_job_id(child_call_id)
    job = await get_status(job_id)
    if not job:
        raise ToolError("Cannot message parent: this sub-agent has no background task context.")
    try:
        config = _extract_job_config(
            job,
            required_operation="sub_agent_async",
            current_conversation_id=conversation_id,
            child_access=True,
        )
    except (PermissionError, ValueError) as exc:
        raise ToolError(str(exc)) from exc

    sub_agent_name = config.get("tool_name") if isinstance(config.get("tool_name"), str) else None

    # Aggregate per-conversation budget. The per-child budget below bounds one
    # child, but a woken parent can dispatch more children that each wake again,
    # so total interim fan-out per conversation is unbounded without this cap.
    # Checked FIRST so a rejection here never burns a slot off the per-child
    # counter (which would otherwise permanently shrink that child's budget for
    # a message it never sent). Over budget, nothing is written and the parent is
    # not woken.
    conversation_wake_count = await increment_conversation_wake_count(
        tenant_id=get_tenant_id(),
        conversation_id=conversation_id,
    )
    aggregate_budget = conversation_wake_budget()
    if conversation_wake_count > aggregate_budget:
        logger.warning(
            "Conversation parent-message wake budget exhausted; message dropped and parent not woken",
            data={
                "task_id": job_id,
                "conversation_id": conversation_id,
                "child_call_id": child_call_id,
                "conversation_wake_count": conversation_wake_count,
                "budget": aggregate_budget,
            },
        )
        return {
            "sent": False,
            "task_id": job_id,
            "mode": mode,
            "parent_wake_enqueued": False,
            "note": (
                "Message not sent: this conversation has reached its aggregate parent-message budget across all "
                "sub-agents. Stop messaging the parent, finish your work, and let it complete."
            ),
        }

    # Per-delegation wake budget. Incremented only after the aggregate gate
    # passes and immediately before persistence, so a looping child past the cap
    # cannot keep appending parts and burning seq blocks; over budget we persist
    # nothing further and return the "wrap up" note.
    wake_count = await increment_child_message_wake_count(job_id)
    if wake_count > _CHILD_MESSAGE_WAKE_BUDGET:
        logger.warning(
            "Child→parent wake budget exhausted; message dropped and parent not woken",
            data={
                "task_id": job_id,
                "child_call_id": child_call_id,
                "wake_count": wake_count,
                "budget": _CHILD_MESSAGE_WAKE_BUDGET,
            },
        )
        return {
            "sent": False,
            "task_id": job_id,
            "mode": mode,
            "parent_wake_enqueued": False,
            "note": (
                "Message not sent: this task has reached its parent-message budget. Stop messaging the parent, "
                "finish your work, and let it complete."
            ),
        }

    from framework.database.connection import get_database
    from framework.services.conversation_service import ConversationService
    from framework.services.outbox_handlers import HANDLER_TRIGGER_CHILD_MESSAGE_WAKE
    from framework.services.outbox_service import enqueue_outbox_in_session, schedule_outbox_apply

    user_id = get_user_id()
    if not isinstance(user_id, str) or not user_id:
        raise ToolError("Cannot message parent without user context.")
    message_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
    db = await get_database()
    async with db.async_session_factory() as session:
        persisted = await _persist_child_message_in_scope(
            conversation_id=conversation_id,
            child_call_id=child_call_id,
            root_call_id=root_call_id,
            sub_agent_name=sub_agent_name,
            message=message,
            mode=mode,
            seq=message_seq,
            session=session,
        )
        wake_payload = {
            "user_id": user_id,
            "job_id": job_id,
            "conversation_id": conversation_id,
            "sub_agent_name": sub_agent_name or "sub-agent",
            "child_call_id": child_call_id,
            "message": message,
            "wants_reply": mode == "send_and_wait",
            "seq": persisted.seq,
        }
        wake_outbox_id = await enqueue_outbox_in_session(
            session,
            HANDLER_TRIGGER_CHILD_MESSAGE_WAKE,
            wake_payload,
        )
        await session.commit()

    response: dict[str, Any] = {
        "sent": True,
        "task_id": job_id,
        "mode": mode,
        "message_part_id": persisted.id,
        "message_seq": persisted.seq,
        "parent_wake_enqueued": True,
    }

    # Persisting the child transcript row and wake intent in one transaction
    # prevents a process death from leaving a delivered child message with no
    # recoverable parent wake. Inline apply remains only the low-latency path;
    # the outbox worker retries the committed row after a crash or handler error.
    try:
        schedule_outbox_apply(
            wake_outbox_id,
            HANDLER_TRIGGER_CHILD_MESSAGE_WAKE,
            wake_payload,
        )
    except (ValueError, TypeError, RuntimeError) as exc:
        logger.warning(
            "Failed to schedule inline child→parent wake; durable outbox worker will retry",
            data={"task_id": job_id, "conversation_id": conversation_id, "error": str(exc)},
        )
    if mode == "send_and_continue":
        response["note"] = "Message sent to the parent agent; continuing your work."
        return response

    # send_and_wait: the parent's woken turn runs concurrently (scheduled above);
    # poll this sub-agent's own scope for the parent's injected reply (the parent
    # answers via message_sub_agent, which writes into this child's scope).
    response["note"] = "Message sent to the parent agent."
    reply = await _wait_for_scoped_reply(
        task_id=job_id,
        conversation_id=conversation_id,
        scope_call_id=child_call_id,
        after_seq=persisted.seq,
        timeout_seconds=wait_timeout or _MESSAGE_WAIT_DEFAULT_SECONDS,
        part_types=frozenset({"user"}),
        matches=_matches_parent_reply_part,
    )
    if reply is not None:
        # The parent's reply is delivered here as this tool's result. It is also
        # an injected user part in the child's scope, so mark it consumed to keep
        # the child's next turn-boundary injection sweep from re-delivering the
        # same reply (exactly-once).
        from framework.services.conversation_service import ConversationService

        await ConversationService.mark_parent_reply_consumed_inline(reply["part_id"])
        response[CONSUMED_REPLY_SEQ_KEY] = reply["seq"]
    response["reply_ready"] = reply is not None
    response["reply"] = reply
    if reply is None:
        parent_ran = await _parent_wake_turn_ran(
            job_id=job_id,
            seq=persisted.seq,
        )
        response["parent_ran"] = parent_ran
        if parent_ran:
            response["no_reply_reason"] = "parent_ran_no_reply"
            response["note"] = (
                "The parent agent ran but did not reply before the wait timed out. Do NOT keep waiting: proceed with "
                "an explicit stated assumption (say what you are assuming) and continue your work; the parent may "
                "still reply on its next turn and you can adjust then."
            )
        else:
            response["no_reply_reason"] = "wake_not_observed"
            response["note"] = (
                "No parent turn was observed before the wait timed out (it may not have run yet). Do NOT keep "
                "waiting: proceed with an explicit stated assumption (say what you are assuming) and continue your "
                "work; the parent may still reply on its next turn and you can adjust then."
            )
    return response


@tool(
    label="Stop Sub-agent",
    requires_sub_agents=True,
    tags=["sub_agent", "background", "capability"],
    group="Agent Capabilities",
    icon="x_circle",
    description=(
        "Stop a running or queued background sub-agent you delegated to. Interrupts a mid-run sub-agent cleanly "
        "via the same cancellation path the UI uses."
    ),
)
async def stop_sub_agent(
    task_id: BackgroundTaskId,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """
    Cancel a non-blocking background sub-agent.

    A running sub-agent is interrupted via its cancellation token; a queued one
    is marked cancelled before it starts. On cancel the framework skips the
    completion follow-up, so stopping a sub-agent you initiated does not push a
    spurious "completed" turn.

    Args:
        task_id: The task_id returned by the delegation tool result.
    """
    job = await get_status(task_id)
    if not job:
        raise ToolError(f"Background task not found: {task_id}")

    try:
        config = _extract_job_config(
            job,
            required_operation="sub_agent_async",
            current_conversation_id=_runtime_conversation_id(runtime),
        )
    except (PermissionError, ValueError) as exc:
        raise ToolError(str(exc)) from exc

    raw_status = str(job.get("status") or "unknown")
    if is_terminal_async_job_status(raw_status):
        return _already_finished_stop_result(task_id, raw_status)

    if raw_status == "queued":
        if await mark_cancelled(task_id, _STOP_REASON):
            return {
                "task_id": task_id,
                "stopped": True,
                "status": "cancelled",
                "confirmed": True,
                "note": "Queued sub-agent cancelled before it started.",
            }
        # It left the queue while we looked: it either finished or started.
        raw_status = await _current_raw_status(task_id)
        if is_terminal_async_job_status(raw_status):
            return _already_finished_stop_result(task_id, raw_status)

    tool_call_id = config.get("tool_call_id")
    if not isinstance(tool_call_id, str) or not tool_call_id.strip():
        raise ToolError("Cannot stop sub-agent: task has no cancellation handle.")
    tool_call_id = tool_call_id.strip()
    tenant_id = runtime.identity.tenant_id
    user_id = runtime.identity.user_id
    if not tenant_id or not user_id:
        raise ToolError("stop_sub_agent requires an authenticated user and tenant.")

    if not await cancel_call(tool_call_id, tenant=tenant_id, user_id=user_id):
        # The run's call is not registered here or in Redis (claimed but not yet
        # registered, or a delivery failure). Mirror the UI run-stop path: a
        # task that finished meanwhile is already finished; otherwise leave an
        # owner-scoped stop marker its registration consumes, and cancel the
        # job row, which is the authority the completion follow-up reads.
        raw_status = await _current_raw_status(task_id)
        if is_terminal_async_job_status(raw_status):
            return _already_finished_stop_result(task_id, raw_status)
        queued = await queue_call_cancellation(tool_call_id, tenant=tenant_id, user_id=user_id)
        marked = await mark_cancelled(task_id, _STOP_REASON)
        if not (queued or marked):
            raise ToolError(
                "The stop could not be delivered; the sub-agent is still running. Tell the user, or call "
                "stop_sub_agent again later in this conversation.",
                tool_name="stop_sub_agent",
                error_type="CANCELLATION_UNAVAILABLE",
                is_retryable=False,
                details={"task_id": task_id},
            )

    # The UI's run-stop confirm loop: the job row is the authority.
    for _ in range(_STOP_CONFIRM_ATTEMPTS):
        raw_status = await _current_raw_status(task_id)
        if raw_status == "cancelled":
            return {
                "task_id": task_id,
                "stopped": True,
                "status": "cancelled",
                "confirmed": True,
                "note": "Sub-agent stopped. No completion follow-up will arrive.",
            }
        if is_terminal_async_job_status(raw_status):
            return _already_finished_stop_result(task_id, raw_status)
        await asyncio.sleep(_STOP_CONFIRM_POLL_SECONDS)
    return {
        "task_id": task_id,
        "stopped": True,
        "status": "cancellation_requested",
        "confirmed": False,
        "note": "Stop delivered; the sub-agent halts at its next checkpoint, within seconds. "
        "No completion follow-up will arrive.",
    }


def _already_finished_stop_result(task_id: str, raw_status: str) -> dict[str, Any]:
    status = public_async_job_status(raw_status)
    return {
        "task_id": task_id,
        "stopped": False,
        "status": status,
        "note": f"Sub-agent had already {status}; nothing to stop.",
    }


async def _current_raw_status(task_id: str) -> str:
    job = await get_status(task_id)
    if job is None:
        raise ToolError(f"Background task disappeared while stopping it: {task_id}")
    return str(job["status"])
