"""Structured progress digest for a background sub-agent (``get_agent_progress``).

The digest is read straight from the child's persisted execution scope: no
model call, no message into the child. A running task costs three constant
round trips however long the child has run: the job row (read by the caller),
then the newest activity parts and one status count, gathered.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from framework.agents.sub_agent_progress_evidence import closed_task_evidence
from framework.batch.job_store import is_terminal_async_job_status, public_async_job_status
from framework.batch.subtree_cancellation import has_unfinished_background_descendants
from framework.citations.egress import expand_visible_citation_parts
from framework.context.prompt_text import sanitize_assistant_artifacts
from framework.conversation_management.conversation_service import ConversationService
from framework.conversations.sub_agent_messaging_service import (
    RuntimeScope,
    delegated_conversation_stop_call_id,
    require_runtime_scope,
)
from framework.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
from framework.database.connection import tenant_session_scope
from framework.execution_contract import (
    PENDING_EXECUTION_STATUSES,
    TERMINAL_DETAIL_KEYS,
    TERMINAL_OUTCOME_INCOMPLETE,
    build_execution_part_id,
    build_execution_response_part_id,
)
from framework.security.redaction import redact_text
from framework.tools.content_trust import SUB_AGENT_OUTPUT
from framework.tools.runtime_context import ToolRuntimeContext
from framework.utils.json_types import JsonObject

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

PROGRESS_RECENT_PARTS = 20
RECENT_ACTIVITY_LIMIT = 5
LATEST_MESSAGE_MAX_CHARS = 300
PENDING_PARENT_QUESTION_MAX_CHARS = 500
# A running child with no new activity for this long is reported stale.
STALE_AFTER_SECONDS = 900
_ACTIVITY_PART_TYPES = frozenset({"user", AGENT_TEXT_PART_TYPE, "tool_request", "sub_agent_request"})
_EXECUTION_REQUEST_PART_TYPES = frozenset({"tool_request", "sub_agent_request"})
_PARENT_MESSAGE_KIND = "parent_agent_message"
_TERMINAL_NOTES = {
    "completed": "Its result arrives in a follow-up turn; do not poll for it.",
    "failed": "Its failure is reported in a follow-up turn.",
    "cancelled": "It was stopped; no result will arrive.",
}


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _seconds_since(value: datetime, now: datetime) -> int:
    return int(max((now - _utc(value)).total_seconds(), 0))


def _required_job_datetime(job: Mapping[str, Any], field_name: str) -> datetime:
    value = job.get(field_name)
    if not isinstance(value, datetime):
        raise ValueError(f"Background job {job.get('id')!r} has no {field_name}")
    return value


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _last_activity_at(part: ConversationPartData) -> datetime | None:
    instants = [_utc(value) for value in (part.started_at, part.completed_at) if value is not None]
    return max(instants) if instants else None


def _is_parent_message(part: ConversationPartData) -> bool:
    return part.part_type == "user" and part.extra_metadata.get("message_kind") == _PARENT_MESSAGE_KIND


def _activity_entry(part: ConversationPartData, now: datetime) -> dict[str, Any] | None:
    if part.part_type in _EXECUTION_REQUEST_PART_TYPES:
        kind, tool_name = "tool", part.tool_name
    elif part.part_type == AGENT_TEXT_PART_TYPE:
        kind, tool_name = "text", None
    elif _is_parent_message(part):
        kind, tool_name = "parent_message", None
    else:
        return None
    started = part.started_at or part.completed_at
    return {
        "kind": kind,
        "tool_name": tool_name,
        "status": part.status,
        "seconds": _seconds_since(started, now) if started is not None else None,
    }


def _pending_parent_question(
    parts_newest_first: list[ConversationPartData],
    running_request: ConversationPartData | None,
) -> str | None:
    """The child's question while waiting for a parent reply, including saved calls using the retired name."""
    if running_request is None or running_request.tool_name not in {"message_agent", "message_parent"}:
        return None
    arguments = running_request.input_data
    if arguments is None:
        raise ValueError(f"Agent message request {running_request.id!r} has no input_data")
    if running_request.tool_name == "message_agent" and arguments["recipient"]["type"] != "parent":
        return None
    if arguments.get("mode") != "send_and_wait":
        return None
    if any(_is_parent_message(part) and part.seq > running_request.seq for part in parts_newest_first):
        return None
    return _clip(str(arguments["message"]), PENDING_PARENT_QUESTION_MAX_CHARS)


async def _retained_stop_state(
    task_id: str, conversation_id: str, scope: RuntimeScope, *, session: AsyncSession | None = None
) -> tuple[str | None, bool]:
    """The retained Stop's call id, and whether descendants it covers are still unfinished."""
    async with tenant_session_scope(session) as read_session:
        stop_call_id = await delegated_conversation_stop_call_id(read_session, task_id, scope)
        if stop_call_id is None:
            return None, False
        unfinished = await has_unfinished_background_descendants(
            read_session,
            conversation_id=conversation_id,
            parent_call_id=stop_call_id,
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
        )
    return stop_call_id, unfinished


async def build_progress_snapshot(
    *,
    task_id: str,
    job: Mapping[str, Any],
    conversation_id: str,
    scope_call_id: str,
    tool_name: str,
    runtime: ToolRuntimeContext,
) -> JsonObject:
    """Return the progress digest for one background sub-agent job the caller already authorized."""
    raw_status = str(job["status"])
    snapshot: dict[str, Any] = {
        "task_id": task_id,
        "status": public_async_job_status(raw_status),
        "tool_name": tool_name,
    }
    now = datetime.now(timezone.utc)
    if raw_status in {"completed", "failed"}:
        scope = require_runtime_scope(runtime, "get_agent_progress")
        stop_call_id, unfinished = await _retained_stop_state(task_id, conversation_id, scope)
        if stop_call_id is not None:
            snapshot.update(
                status="cancellation_requested" if unfinished else "cancelled",
                confirmed=not unfinished,
                note="Stop is recorded; unfinished work is stopping." if unfinished else _TERMINAL_NOTES["cancelled"],
            )
            if not unfinished:
                snapshot.update(await closed_task_evidence(task_id=job["id"], job=job, runtime=runtime))
                snapshot["content_trust"] = SUB_AGENT_OUTPUT
            return snapshot
    if raw_status == "queued":
        snapshot["queued_for_seconds"] = _seconds_since(_required_job_datetime(job, "created_at"), now)
        return snapshot
    if is_terminal_async_job_status(raw_status):
        snapshot["note"] = _TERMINAL_NOTES.get(raw_status, "It has finished.")
        if raw_status == "failed":
            error = job.get("error")
            snapshot["error"] = redact_text(error.strip()) if isinstance(error, str) and error.strip() else None
            response = await ConversationService.get_conversation_part(
                build_execution_response_part_id(build_execution_part_id(conversation_id, scope_call_id))
            )
            metadata = response.extra_metadata if response is not None else {}
            if metadata.get("terminal_outcome") == TERMINAL_OUTCOME_INCOMPLETE:
                snapshot["terminal_outcome"] = TERMINAL_OUTCOME_INCOMPLETE
                snapshot.update({key: metadata[key] for key in TERMINAL_DETAIL_KEYS if key in metadata})
                snapshot["note"] = (
                    "It exhausted its execution budget before finishing. Use message_agent with a task recipient and "
                    "this task_id to "
                    "continue from its saved history with a fresh turn budget."
                )
        if raw_status in {"failed", "cancelled"}:
            snapshot.update(await closed_task_evidence(task_id=job["id"], job=job, runtime=runtime))
            snapshot["content_trust"] = SUB_AGENT_OUTPUT
        return snapshot

    parts_newest_first, counts = await asyncio.gather(
        ConversationService.get_conversation_parts(
            conversation_id,
            parent_call_id=scope_call_id,
            part_types=_ACTIVITY_PART_TYPES,
            limit=PROGRESS_RECENT_PARTS,
            newest_first=True,
        ),
        ConversationService.count_scope_execution_requests_by_status(conversation_id, scope_call_id),
    )

    parts_newest_first = await expand_visible_citation_parts(parts_newest_first, surface="sub_agent_progress")
    activity_instants = [instant for part in parts_newest_first if (instant := _last_activity_at(part)) is not None]
    started_at = _required_job_datetime(job, "started_at")
    last_activity = max(activity_instants) if activity_instants else _utc(started_at)
    idle_seconds = _seconds_since(last_activity, now)
    running_request = next(
        (
            part
            for part in parts_newest_first
            if part.part_type in _EXECUTION_REQUEST_PART_TYPES and part.status in PENDING_EXECUTION_STATUSES
        ),
        None,
    )
    pending_question = _pending_parent_question(parts_newest_first, running_request)
    current_step: dict[str, Any] | None
    if not parts_newest_first:
        waiting_on = None
        current_step = None
    elif running_request is not None:
        waiting_on = "parent_reply" if pending_question is not None else "tool"
        request_started = running_request.started_at or last_activity
        current_step = {
            "kind": "tool",
            "tool_name": running_request.tool_name,
            "running_for_seconds": _seconds_since(request_started, now),
        }
    else:
        waiting_on = "model"
        current_step = {"kind": "model", "tool_name": None, "running_for_seconds": idle_seconds}

    latest_text = next(
        (part.content for part in parts_newest_first if part.part_type == AGENT_TEXT_PART_TYPE and part.content),
        None,
    )
    latest_message = (
        _clip(sanitize_assistant_artifacts(latest_text).strip(), LATEST_MESSAGE_MAX_CHARS) if latest_text else None
    )
    recent_activity = [
        entry for part in reversed(parts_newest_first) if (entry := _activity_entry(part, now)) is not None
    ][-RECENT_ACTIVITY_LIMIT:]

    snapshot.update(
        {
            "running_for_seconds": _seconds_since(started_at, now),
            "idle_seconds": idle_seconds,
            "stale": idle_seconds > STALE_AFTER_SECONDS,
            "waiting_on": waiting_on,
            "pending_parent_question": pending_question,
            "current_step": current_step,
            "tool_calls_completed": counts.get("completed", 0),
            "tool_calls_failed": counts.get("failed", 0),
            "recent_activity": recent_activity,
            "latest_message": latest_message or None,
        }
    )
    if latest_message or pending_question is not None:
        snapshot["content_trust"] = SUB_AGENT_OUTPUT
    return snapshot
