"""Transport-neutral agent chat runtime helpers.

This module owns the durable bookkeeping that happens while an agent event
stream is consumed. HTTP SSE and Slack Socket Mode can use different delivery
sinks without forking conversation-run finalization, interaction markers, or
request-lock cleanup.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
import contextlib
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any, Protocol, TypedDict, cast
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_chat_error_classifier import classification_from_error_info, enrich_error_info
from agentflow_core.batch.child_notice_receipts import (
    consume_turn_receipts,
    note_turn_receipts_consumed,
    turn_input_receipts,
)
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.chat_runs.question_manager import get_question_manager
from agentflow_core.config.settings import settings
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.chat_event_fields import event_call_ids, event_metadata, event_type_value
from agentflow_core.conversations.foreground_approval_wait import (
    is_foreground_approval_event,
    require_parked_foreground_approval,
)
from agentflow_core.database.admission_retry import interactive_admission_retry
from agentflow_core.database.connection import get_database
from agentflow_core.database.errors import DatabaseBusyError
from agentflow_core.database.job_control.root_turn_authority import current_root_turn, stopped_by_claim_cancellation
from agentflow_core.database.migration_models import EXECUTION_KIND_KEY, EXECUTION_KINDS, ExecutionKind
from agentflow_core.execution.request_lock import RequestLockLease
from agentflow_core.execution.root_turn_authority import detached_root_turn
from agentflow_core.execution_contract import (
    TERMINAL_OUTCOME_EXECUTION_TIMEOUT,
    TERMINAL_OUTCOME_INCOMPLETE,
    RootTurnAuthorityLost,
    terminal_outcome_from_metadata,
)
from agentflow_core.memory.sleep_time import schedule_memory_creation
from agentflow_core.models.events import USER_INTERACTION_EVENT_TYPES, is_nonblocking_question_content
from agentflow_core.models.executable import Event, EventType
from agentflow_core.models.question_models import QuestionPermissionError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.llm_stream_diagnostics import summarize_llm_stream_diagnostics
from agentflow_core.observability.llmobs import mark_llmobs_span_error, resolve_ml_app, start_llmobs_span
from agentflow_core.security.redaction import error_payload_from_exception, exception_log_data, redact_text
from agentflow_core.streaming.run_contract import run_cancelled_event
from agentflow_core.utils.async_tasks import await_cancellation_safe, every
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import is_exact_str

logger = get_logger()

_USER_INTERACTION_EVENT_TYPE_VALUES = frozenset(event_type.value for event_type in USER_INTERACTION_EVENT_TYPES)
_ACTIVE_INTERACTION_EVENT_TYPE_VALUES = frozenset(
    {
        EventType.APPROVAL_REQUIRED.value,
        EventType.APPROVAL_ESCALATED.value,
        EventType.APPROVAL_PENDING.value,
        EventType.QUESTION_REQUIRED.value,
    }
)
_APPROVAL_INTERACTION_EVENT_TYPE_VALUES = frozenset(
    {
        EventType.APPROVAL_REQUIRED.value,
        EventType.APPROVAL_APPROVED.value,
        EventType.APPROVAL_DENIED.value,
        EventType.APPROVAL_TIMEOUT.value,
        EventType.APPROVAL_CANCELLED.value,
        EventType.APPROVAL_ESCALATED.value,
        EventType.APPROVAL_PENDING.value,
    }
)
CONVERSATION_RUN_FRESHNESS_INTERVAL = timedelta(seconds=60)
CONVERSATION_RUN_FRESHNESS_SHUTDOWN_TIMEOUT_SECONDS = 1.0


class AgentChatEventSink(Protocol):
    """Delivery target for an agent event stream."""

    async def publish(self, event: Any) -> None:
        """Publish one event to the transport."""

    async def finish(self) -> None:
        """Signal transport completion."""


def _attach_budget_warning(event: Any, warning: Mapping[str, object]) -> Any:
    """Attach a viewer-scoped warning to the root terminal event."""
    if isinstance(event, Event):
        content = dict(event.content) if isinstance(event.content, dict) else {"result": event.content}
        content["budget_warning"] = warning
        return replace(event, content=content)
    if isinstance(event, dict):
        projected = dict(event)
        raw_content = projected.get("content")
        content = dict(raw_content) if isinstance(raw_content, dict) else {"result": raw_content}
        content["budget_warning"] = warning
        projected["content"] = content
        return projected
    return event


# Ceiling for the coarse interval at which the consume loop flushes a progress
# stamp to the shared detached-run store. Bounds progress writes to one per
# interval regardless of event volume, and is the granularity at which a
# mid-flight tool call (between its START and END) keeps refreshing progress so
# a long tool that emits no events is not mistaken for an idle run.
_DETACHED_PROGRESS_HEARTBEAT_MAX_SECONDS = 10.0
# Lower bound so an aggressively-short idle window cannot drive the heartbeat
# down to a hot loop that hammers Redis every tick.
_DETACHED_PROGRESS_HEARTBEAT_MIN_SECONDS = 1.0
# Heartbeats that must fit inside the idle window: the busy-run progress stamp
# has to land comfortably before the idle watchdog would cancel, so the
# heartbeat is bounded below the operator-configurable idle window rather than
# being a fixed constant a low idle setting could outrun.
_DETACHED_PROGRESS_HEARTBEAT_IDLE_DIVISOR = 3


def _detached_progress_heartbeat_seconds() -> float:
    """Heartbeat interval bounded below the configured idle-cancel window.

    Derived from ``DETACHED_RUN_IDLE_CANCEL_SECONDS`` so a low idle window
    (≤ ~30s) still gets several progress stamps per window instead of being
    idle-cancelled between fixed 10s heartbeats; clamped to a sane floor so a
    tiny idle window cannot turn the heartbeat into a Redis hot loop.
    """
    idle_window = settings.DETACHED_RUN_IDLE_CANCEL_SECONDS
    derived = idle_window / _DETACHED_PROGRESS_HEARTBEAT_IDLE_DIVISOR
    return max(
        _DETACHED_PROGRESS_HEARTBEAT_MIN_SECONDS,
        min(_DETACHED_PROGRESS_HEARTBEAT_MAX_SECONDS, derived),
    )


@dataclass(slots=True)
class AgentChatConsumptionResult:
    """Terminal status for a consumed agent stream."""

    status: str
    error_info: dict[str, Any] | None
    sink_failed: bool = False


def conversation_interaction_marker_id(conversation_id: str, kind: str, request_id: str) -> str:
    key = f"{conversation_id}:{kind}:{request_id}"
    return f"cm_{kind}_{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:24]}"


def _interaction_marker_kind(raw_event_type: str) -> str:
    return "needs_approval" if raw_event_type in _APPROVAL_INTERACTION_EVENT_TYPE_VALUES else "needs_reply"


async def auto_skip_pending_question_requests(*, conversation_id: str, user_id: str) -> None:
    """Skip active question requests and resolve stale question markers for a fresh user prompt."""
    try:
        markers = await ConversationService.list_markers(
            conversation_id,
            user_id=user_id,
            kind="needs_reply",
            state="active",
            limit=100,
        )
    except Exception as exc:  # noqa: BLE001 - log independent stale-question cleanup failures without rejecting new input
        logger.warning(
            "Failed to list pending question markers",
            event="chat.question_markers.list_failed",
            data={"conversation_id": conversation_id, **exception_log_data(exc)},
            exc_info=True,
        )
        return
    if not markers:
        return

    question_manager = get_question_manager()
    for marker in markers:
        if marker.source_type != "question_request" or not marker.source_id:
            continue

        request_id = marker.source_id
        try:
            accepted = await question_manager.respond_to_question(
                request_id=request_id,
                responder=user_id,
                answers={},
                skipped=True,
            )
        except QuestionPermissionError as exc:
            logger.warning(
                "Not auto-skipping question",
                event="chat.question.auto_skip_rejected",
                data={"request_id": request_id, "conversation_id": conversation_id, **exception_log_data(exc)},
            )
            continue
        except Exception as exc:  # noqa: BLE001 - log independent stale-question cleanup failures without rejecting new input
            logger.warning(
                "Failed to auto-skip question",
                exc_info=True,
                event="chat.question.auto_skip_failed",
                data={"request_id": request_id, "conversation_id": conversation_id, **exception_log_data(exc)},
            )
            continue
        if not accepted:
            logger.info(f"Resolving stale question marker {marker.id} for unavailable question {request_id}")

        try:
            await ConversationService.resolve_marker(marker.id)
        except Exception as exc:  # noqa: BLE001 - log independent stale-question cleanup failures without rejecting new input
            logger.warning(
                "Failed to resolve question marker",
                exc_info=True,
                event="chat.question_marker.resolve_failed",
                data={"marker_id": marker.id, "conversation_id": conversation_id, **exception_log_data(exc)},
            )


def event_content(event: Any) -> Any:
    if isinstance(event, Event):
        return event.content
    if isinstance(event, dict):
        return event.get("content")
    return None


def interaction_event_content(event: Any) -> JsonObject:
    if isinstance(event, Event):
        return event.interaction_content
    content = event_content(event)
    if type(content) is not dict:
        raise TypeError("User-interaction event content must be a JSON object")
    request_id = content.get("id")
    if not isinstance(request_id, str) or not request_id or request_id != request_id.strip():
        raise ValueError("User-interaction event content.id must be a non-empty unpadded string")
    return content


def extract_event_request_id(event: Any) -> str:
    return interaction_event_content(event)["id"]


def error_info_from_event(event: Any) -> JsonObject:
    content = event_content(event)
    classification: Mapping[str, object] = {}
    if isinstance(content, dict):
        classification = classification_from_error_info(content)
        error_type = content.get("error_type") or "ExecutionError"
        if "error_message" in content and content.get("error_message") is not None:
            error_message = content["error_message"]
        elif "message" in content and content.get("message") is not None:
            error_message = content["message"]
        else:
            error_message = str(content)
    else:
        error_type = "ExecutionError"
        error_message = str(content) if content is not None else "Execution failed"
    call_id, parent_call_id, root_call_id = event_call_ids(event)
    info = {
        "error_type": redact_text(str(error_type), max_chars=256),
        "error_message": redact_text(str(error_message)),
        "call_id": call_id,
        "parent_call_id": parent_call_id,
        "root_call_id": root_call_id,
        **classification,
    }

    metadata = event_metadata(event)
    terminal_outcome, _terminal_status = terminal_outcome_from_metadata(metadata)
    if terminal_outcome is not None:
        info["terminal_outcome"] = terminal_outcome
        info.update(terminal_error_response_flags(metadata))
    diagnostics = summarize_llm_stream_diagnostics(metadata.get("llm_stream_diagnostics"))
    if diagnostics:
        info["llm_stream_diagnostics"] = diagnostics
    return info


def is_root_error_event(event: Any, root_call_id: str | None) -> bool:
    if event_type_value(event) != EventType.ERROR.value:
        return False
    call_id, _, event_root_call_id = event_call_ids(event)
    effective_root_call_id = root_call_id or event_root_call_id
    return bool(call_id and effective_root_call_id and call_id == effective_root_call_id)


def error_info_from_end_result(result: Any) -> JsonObject | None:
    if not isinstance(result, dict) or result.get("success") is not False or "error_message" not in result:
        return None
    return {
        "error_type": redact_text(str(result.get("error_type") or "ToolError"), max_chars=256),
        "error_message": redact_text(str(result["error_message"])),
        **classification_from_error_info(result),
    }


def root_end_error_info(event: Any, root_call_id: str | None) -> JsonObject | None:
    if event_type_value(event) != EventType.END.value:
        return None
    call_id, _, event_root_call_id = event_call_ids(event)
    effective_root_call_id = root_call_id or event_root_call_id
    if not (call_id and effective_root_call_id and call_id == effective_root_call_id):
        return None
    content = event_content(event)
    if not isinstance(content, dict):
        return None
    error_info = error_info_from_end_result(content.get("result"))
    if error_info is None:
        return None
    return {
        **error_info,
        "call_id": call_id,
        "root_call_id": effective_root_call_id,
    }


def _fallback_terminal_error_info(outcome: str, *, call_id: str, root_call_id: str) -> dict[str, Any]:
    if outcome == TERMINAL_OUTCOME_EXECUTION_TIMEOUT:
        error_type = "ExecutionTimeout"
        error_message = "Agent run timed out before completing."
    elif outcome == TERMINAL_OUTCOME_INCOMPLETE:
        error_type = "ExecutionIncomplete"
        error_message = "Agent run stopped before producing a complete result."
    else:
        error_type = "ExecutionError"
        error_message = "Agent run failed."
    error_info = {
        "error_type": error_type,
        "error_message": error_message,
        "terminal_outcome": outcome,
        "call_id": call_id,
        "root_call_id": root_call_id,
    }
    return {
        **error_info,
        **classification_from_error_info(error_info),
    }


def root_end_terminal_status(event: Any, root_call_id: str | None) -> tuple[str, JsonObject | None] | None:
    if event_type_value(event) != EventType.END.value:
        return None
    call_id, _, event_root_call_id = event_call_ids(event)
    effective_root_call_id = root_call_id or event_root_call_id
    if not (call_id and effective_root_call_id and call_id == effective_root_call_id):
        return None
    metadata_outcome, status = terminal_outcome_from_metadata(event_metadata(event))
    if metadata_outcome is None or status is None:
        return None
    if status in {"completed", "cancelled"}:
        return status, None
    content = event_content(event)
    result = content.get("result") if isinstance(content, dict) else None
    error_info = error_info_from_end_result(result)
    if error_info is None:
        error_info = _fallback_terminal_error_info(
            metadata_outcome,
            call_id=call_id,
            root_call_id=effective_root_call_id,
        )
    else:
        error_info = {
            **error_info,
            "terminal_outcome": metadata_outcome,
            "call_id": call_id,
            "root_call_id": effective_root_call_id,
        }
    return status, error_info


def is_root_end_event(event: Any, root_call_id: str | None) -> bool:
    if event_type_value(event) != EventType.END.value:
        return False
    call_id, _, event_root_call_id = event_call_ids(event)
    effective_root_call_id = root_call_id or event_root_call_id
    return bool(call_id and effective_root_call_id and call_id == effective_root_call_id)


def root_end_cancelled_info(event: Any, root_call_id: str | None) -> JsonObject | None:
    terminal_status = root_end_terminal_status(event, root_call_id)
    if terminal_status is None or terminal_status[0] != "cancelled":
        return None
    call_id, _, event_root_call_id = event_call_ids(event)
    effective_root_call_id = root_call_id or event_root_call_id
    metadata_outcome, _status = terminal_outcome_from_metadata(event_metadata(event))
    return {
        "terminal_outcome": metadata_outcome,
        "call_id": call_id,
        "root_call_id": effective_root_call_id,
    }


def root_max_turns_truncation_info(event: Any, root_call_id: str | None) -> JsonObject | None:
    if event_type_value(event) != EventType.REFINEMENT.value:
        return None
    call_id, _, event_root_call_id = event_call_ids(event)
    effective_root_call_id = root_call_id or event_root_call_id
    if not (call_id and effective_root_call_id and call_id == effective_root_call_id):
        return None
    content = event_content(event)
    if not isinstance(content, dict):
        return None
    if content.get("stop_reason") != "max_turns" or content.get("truncated") is not True:
        return None
    return {
        "error_type": "MaxTurnsExceeded",
        "error_message": "Agent run reached its maximum turn budget before completing the requested work.",
        "stop_reason": "max_turns",
        "truncated": True,
        "max_turns": content.get("max_turns"),
        "turns": content.get("turns"),
        "call_id": call_id,
        "root_call_id": effective_root_call_id,
    }


def root_event_run_status(event: Any, root_call_id: str | None) -> tuple[str, JsonObject | None] | None:
    """Classify a root event for streamed, collected and hidden turns."""
    if is_root_error_event(event, root_call_id):
        error = error_info_from_event(event)
        return ("cancelled", None) if error.get("error_type") == "OperationCancelled" else ("failed", error)
    if terminal := root_end_terminal_status(event, root_call_id):
        return terminal
    if error := root_end_error_info(event, root_call_id) or root_max_turns_truncation_info(event, root_call_id):
        return "failed", error
    return None


def derive_run_status_from_events(
    events: Sequence[object],
    *,
    root_call_id: str | None = None,
) -> tuple[str, JsonObject | None]:
    for event in reversed(events):
        if terminal := root_event_run_status(event, root_call_id):
            return terminal
        if is_foreground_approval_event(event):
            return "waiting_for_user", None
    return "completed", None


class TerminalErrorResponseFlags(TypedDict, total=False):
    """Truncation markers a terminal error lifts onto the chat response."""

    truncated: bool
    stop_reason: str


def terminal_error_response_flags(error_info: Mapping[str, object] | None) -> TerminalErrorResponseFlags:
    if not isinstance(error_info, dict):
        return {}
    flags: TerminalErrorResponseFlags = {}
    if error_info.get("truncated") is True:
        flags["truncated"] = True
    stop_reason = error_info.get("stop_reason")
    if isinstance(stop_reason, str) and stop_reason:
        flags["stop_reason"] = stop_reason
    return flags


def _require_conversation_run_user_id(user_id: str) -> None:
    if not is_exact_str(user_id):
        raise ValueError("user_id must be a non-empty canonical string")


ACCEPTED_REQUEST_METADATA_KEY = "accepted_request"
RETRY_OF_RUN_ID_METADATA_KEY = "retry_of_run_id"


async def start_conversation_run(
    *,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    user_id: str,
    agent_id: str,
    stream: bool,
    origin_type: str,
    execution_kind: ExecutionKind,
    client_call_id: str | None = None,
    accepted_request: JsonObject | None = None,
    retry_of_run_id: str | None = None,
    session: AsyncSession | None = None,
    run_id: str | None = None,
) -> str:
    """Persist the root conversation run and fail if lifecycle tracking cannot start.

    ``session`` creates the run inside the caller's transaction. ``execution_kind`` "foreground" marks a
    human-requested turn; background turns yield to it. ``accepted_request`` is a chat turn's sanitized
    request snapshot (``ACCEPTED_REQUEST_METADATA_KEY``), the identity a failed-turn retry must match;
    ``retry_of_run_id`` names the failed run a retry answers.
    """
    _require_conversation_run_user_id(user_id)
    if execution_kind not in EXECUTION_KINDS:
        raise ValueError(f"execution_kind must be one of {sorted(EXECUTION_KINDS)}")
    if retry_of_run_id is not None and accepted_request is None:
        raise ValueError("A failed-turn retry run requires the accepted request it repeats")
    run = await ConversationService.create_run(
        run_id=run_id,
        conversation_id=conversation_id,
        message_id=message_id,
        root_call_id=root_call_id,
        user_id=user_id,
        status="running",
        metadata={
            "agent_id": agent_id,
            "stream": stream,
            "origin_type": origin_type,
            EXECUTION_KIND_KEY: execution_kind,
            **({"client_call_id": client_call_id} if client_call_id else {}),
            **({ACCEPTED_REQUEST_METADATA_KEY: accepted_request} if accepted_request is not None else {}),
            **({RETRY_OF_RUN_ID_METADATA_KEY: retry_of_run_id} if retry_of_run_id is not None else {}),
        },
        session=session,
    )
    return run.id


async def _settle_stopped_run(run_id: str) -> None:
    """Record a run whose producer a Stop ended as cancelled, whatever the producer's last write raised.

    The Stop ended the producer's job claim and with it the producer's authority over the run, so the
    producer records the outcome as an independent writer, exactly as it records a failure it cannot fence.
    """
    try:
        with detached_root_turn():
            await await_cancellation_safe(ConversationService.finalize_run(run_id, status="cancelled"))
    except Exception as exc:  # noqa: BLE001 - orphan recovery settles a run whose cancellation could not be written
        logger.error(
            f"Failed to settle stopped conversation run {run_id} as cancelled; orphan recovery will settle it",
            event="conversation_run.settle_failed",
            data={"run_id": run_id, "error_type": type(exc).__name__},
            exc_info=True,
        )


async def _run_deleted(run_id: str) -> bool:
    """Whether the run row is gone; runs are only removed by their conversation's cascading delete."""
    try:
        return await ConversationService.get_run(run_id) is None
    except Exception:  # noqa: BLE001 - an unanswered probe keeps the settlement failure an error
        logger.warning(
            f"Could not check whether conversation run {run_id} still exists",
            event="conversation_run.existence_probe_failed",
            data={"run_id": run_id},
            exc_info=True,
        )
        return False


async def settle_conversation_run(
    *,
    run_id: str | None,
    status: str,
    error_info: JsonObject | None = None,
) -> JsonObject | None:
    """Finalize the root run; when that fails, still leave the run failed.

    A completed turn consumes the child-notice receipts its input history
    included in the same transaction that records the outcome, so a failed
    finalization never loses a receipt. Returns ``None`` when the requested
    outcome was recorded. Otherwise returns the failure the turn settled with;
    the caller must report the turn as that failure. When even the failed write
    cannot land, orphan recovery (``ConversationService.reap_orphaned_run``)
    settles the run later. A run deleted with its conversation mid-turn has
    nothing left to settle: the failure is returned without a second write.
    """
    interrupted_owner = current_root_turn()
    if (
        status == "cancelled"
        and interrupted_owner is not None
        and interrupted_owner.run_id == run_id
        and interrupted_owner.preserved_for_recovery
    ):
        return None
    receipts = turn_input_receipts() if status == "completed" else frozenset()
    try:
        if status == "waiting_for_user":
            if run_id is None:
                raise ValueError("Foreground approval requires its admitted run")
            await require_parked_foreground_approval(run_id)
            return None
        if run_id is None:
            if receipts:
                await consume_turn_receipts()
            return None
        for attempt in range(3):
            try:
                # A Stop's cancellation signal can land while the outcome is being written; the write still
                # finishes first, so a stopped turn never leaves its run open for orphan recovery.
                settled = await await_cancellation_safe(
                    ConversationService.finalize_run(
                        run_id, status=status, error_info=error_info, consume_receipt_seqs=receipts
                    )
                )
                break
            except DatabaseBusyError as exc:
                # Admission rejects before the finalization transaction starts.
                # Retry only that write, never the completed provider execution or
                # an SQL/commit failure whose outcome could be uncertain.
                if attempt == 2 or exc.retry_after_seconds > 5:
                    raise
                logger.warning(
                    "Retrying conversation completion after database admission saturation",
                    event="conversation_run.finalize_admission_retry",
                    data={"run_id": run_id, "attempt": attempt + 1, "scope": exc.scope},
                )
                await asyncio.sleep(exc.retry_after_seconds)
        if settled is not None and settled.status == "completed":
            note_turn_receipts_consumed(receipts)
        return None
    except Exception as exc:  # noqa: BLE001 - a run must not stay open because its requested outcome failed to land
        if run_id is not None and status in {"failed", "cancelled"} and stopped_by_claim_cancellation(exc):
            # A Stop ended this producer's claim: whatever the turn raised, it was stopped.
            await _settle_stopped_run(run_id)
            return None
        failure = {
            **error_payload_from_exception(exc),
            "terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE,
            "requested_status": status,
        }
        if run_id is not None and isinstance(exc, RootTurnAuthorityLost) and await _run_deleted(run_id):
            # Deleting a conversation cascades to its runs, which ends the turn's root-turn lease.
            logger.info(
                f"Conversation run {run_id} was deleted with its conversation before it settled as {status}; "
                "nothing is left to settle",
                event="conversation_run.settle_skipped_run_deleted",
                data={"run_id": run_id, "requested_status": status},
            )
            return failure
        retry = "retrying without its root-turn lease" if status == "failed" else "settling it as failed instead"
        logger.error(
            f"Failed to settle conversation run {run_id} as {status}; {retry}",
            event="conversation_run.finalize_failed",
            data={"run_id": run_id, "requested_status": status, "error_type": type(exc).__name__},
            exc_info=True,
        )
    if run_id is None:
        return failure
    try:
        # The run belongs to this caller even when its root-turn authority was lost.
        with detached_root_turn():
            await await_cancellation_safe(ConversationService.finalize_run(run_id, status="failed", error_info=failure))
    except Exception as exc:  # noqa: BLE001 - orphan recovery settles a run whose failure could not be written
        logger.error(
            f"Failed to settle conversation run {run_id} as failed; orphan recovery will settle it",
            event="conversation_run.settle_failed",
            data={"run_id": run_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
    return failure


async def refresh_conversation_run_activity_best_effort(run_id: str | None) -> None:
    """Refresh an active root run without blocking chat on lifecycle bookkeeping failures."""
    if run_id is None:
        return
    try:
        await ConversationService.refresh_run_activity(run_id)
    except Exception as e:  # noqa: BLE001 - log heartbeat failure while the execution owner retains its lease
        logger.warning(
            "Failed to refresh conversation run",
            event="chat.run_activity.refresh_failed",
            data={"run_id": run_id, **exception_log_data(e)},
            exc_info=True,
        )


async def _refresh_conversation_run_until_stopped(
    *,
    run_id: str,
    stop_event: asyncio.Event,
    interval_seconds: float | None = None,
) -> None:
    interval = CONVERSATION_RUN_FRESHNESS_INTERVAL.total_seconds() if interval_seconds is None else interval_seconds
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
            return
        except asyncio.TimeoutError:
            pass
        await refresh_conversation_run_activity_best_effort(run_id)


def _discard_run_freshness_task_result(task: asyncio.Task[None]) -> None:
    with contextlib.suppress(asyncio.CancelledError, Exception):
        task.result()


async def _stop_run_freshness_task(
    task: asyncio.Task[None] | None,
    *,
    stop_event: asyncio.Event,
    run_id: str | None,
) -> None:
    stop_event.set()
    if task is None:
        return
    task.cancel()
    done, pending = await asyncio.wait({task}, timeout=CONVERSATION_RUN_FRESHNESS_SHUTDOWN_TIMEOUT_SECONDS)
    if pending:
        task.add_done_callback(_discard_run_freshness_task_result)
        logger.warning(
            f"Timed out stopping conversation run freshness task for run_id={run_id}",
            event="chat.run_freshness.stop_timeout",
        )
        return
    for completed_task in done:
        _discard_run_freshness_task_result(completed_task)


@contextlib.asynccontextmanager
async def conversation_run_freshness(run_id: str | None) -> AsyncIterator[None]:
    """Refresh a root run's ``updated_at`` while the wrapped work executes.

    Long-lived run consumers must heartbeat the run row or stale-run
    recovery fails a live run mid-flight once it exceeds the staleness
    threshold. ``consume_agent_chat_stream`` manages its freshness task
    inline; this wrapper serves run consumers without a sink/relay, such
    as the shielded non-stream chat execution.
    """
    if run_id is None:
        yield
        return
    stop_event = asyncio.Event()
    task = asyncio.create_task(
        _refresh_conversation_run_until_stopped(run_id=run_id, stop_event=stop_event),
        name=f"conversation_run_freshness_{run_id}",
    )
    try:
        yield
    finally:
        await _stop_run_freshness_task(task, stop_event=stop_event, run_id=run_id)


async def record_conversation_run_event_markers(
    *,
    event: Any,
    conversation_id: str,
    user_id: str | None,
    run_id: str | None,
) -> None:
    """Project interaction events into markers for future inbox filters."""
    raw_event_type = event_type_value(event)
    if raw_event_type not in _USER_INTERACTION_EVENT_TYPE_VALUES:
        return
    if isinstance(event, Event) and event.seq is None:
        raise ValueError(f"Event missing seq (call_id={event.call_id}, type={event.type.value})")

    request_id = extract_event_request_id(event)
    if is_nonblocking_question_content(raw_event_type, interaction_event_content(event)):
        # The run keeps going and the durable question row owns pending state;
        # a needs-reply marker would park the run as waiting_for_user.
        return

    if raw_event_type in _ACTIVE_INTERACTION_EVENT_TYPE_VALUES:
        kind = _interaction_marker_kind(raw_event_type)
        source_type = "approval_request" if kind == "needs_approval" else "question_request"
        call_id, parent_call_id, root_call_id = event_call_ids(event)
        marker_value = {
            "request_id": request_id,
            "run_id": run_id,
            "call_id": call_id,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id,
        }
        content = interaction_event_content(event)
        if raw_event_type == EventType.APPROVAL_ESCALATED.value or (
            raw_event_type == EventType.APPROVAL_PENDING.value and content.get("escalated") is True
        ):
            marker_value["escalated"] = True
        marker_id = conversation_interaction_marker_id(conversation_id, kind, request_id)
        try:
            await ConversationService.project_marker_and_run_status(
                marker_id=marker_id,
                conversation_id=conversation_id,
                user_id=user_id,
                kind=kind,
                marker_state="active",
                run_id=run_id,
                source_type=source_type,
                source_id=request_id,
                value=marker_value,
            )
        except Exception as exc:  # noqa: BLE001 - log marker projection failure without interrupting canonical execution
            logger.warning(
                f"Failed to project {kind} marker/run status",
                event="conversation_marker_projection_failed",
                data={
                    "operation": "project",
                    "kind": kind,
                    "marker_id": marker_id,
                    "request_id": request_id,
                    "run_id": run_id,
                    "exception_type": type(exc).__name__,
                },
                conversation_id=conversation_id,
                call_id=call_id,
                exc_info=True,
            )
        return

    kind = _interaction_marker_kind(raw_event_type)
    marker_id = conversation_interaction_marker_id(conversation_id, kind, request_id)
    try:
        await ConversationService.project_marker_and_run_status(
            marker_id=marker_id,
            conversation_id=conversation_id,
            kind=kind,
            marker_state="resolved",
            run_id=run_id,
        )
    except Exception as exc:  # noqa: BLE001 - log marker projection failure without interrupting canonical execution
        logger.warning(
            f"Failed to resolve {kind} marker/run status",
            event="conversation_marker_projection_failed",
            data={
                "operation": "resolve",
                "kind": kind,
                "marker_id": marker_id,
                "request_id": request_id,
                "run_id": run_id,
                "exception_type": type(exc).__name__,
            },
            conversation_id=conversation_id,
            exc_info=True,
        )


class _DetachedProgressHeartbeat:
    """Flushes a detached run's progress stamp to the shared store on a timer.

    The consume loop records activity synchronously (per emitted event, and
    by tracking which non-root tool/sub-agent calls are open between their
    ``START`` and ``END``). This task flushes a single progress stamp per
    coarse interval whenever there was activity since the last flush OR a
    tool call is currently in flight — so a long-running tool that emits no
    events for longer than the idle window still refreshes progress and is
    not mistaken for an abandoned run, while a genuinely stuck run (no events,
    no open tool) stops refreshing and becomes idle-cancellable.
    """

    def __init__(self, root_call_id: str, note_progress: Callable[[str], Awaitable[None]], interval: float) -> None:
        self._root_call_id = root_call_id
        self._note_progress = note_progress
        self._interval = interval
        self._open_tool_calls: set[str] = set()
        self._activity_since_flush = False

    def observe(self, event: Any) -> None:
        """Record per-event activity and open/close tool-call tracking."""
        self._activity_since_flush = True
        call_id, _parent_call_id, event_root_call_id = event_call_ids(event)
        if not call_id or call_id == (event_root_call_id or self._root_call_id):
            # Root-call events are the run itself, not a nested tool/sub-agent.
            return
        event_type = event_type_value(event)
        if event_type == EventType.START.value:
            self._open_tool_calls.add(call_id)
        elif event_type == EventType.END.value:
            self._open_tool_calls.discard(call_id)

    async def run(self) -> None:
        try:
            async for _tick in every(self._interval):
                if self._activity_since_flush or self._open_tool_calls:
                    self._activity_since_flush = False
                    await self._note_progress(self._root_call_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — background heartbeat: log loudly, never leak
            logger.exception(
                f"Detached-run progress heartbeat for {self._root_call_id} failed",
                event="chat.detached_run.heartbeat_failed",
            )


@dataclass(slots=True)
class _StreamConsumption:
    """Mutable outcome of one consumed stream, shared by its event loop and its durable cleanup."""

    sink: AgentChatEventSink
    conversation_id: str
    root_call_id: str
    conversation_run_id: str | None
    error_event_factory: Callable[[str, dict[str, Any]], Any] | None
    final_status: str = "completed"
    error_info: dict[str, Any] | None = None
    sink_failed: bool = False
    root_error_published: bool = False
    budget_warning_attached: bool = False

    async def publish_root_error(self, during: str) -> None:
        """Publish the root error event for ``error_info``; a sink failure is recorded, never raised."""
        error_event_factory = cast(Callable[[str, dict[str, Any]], Any], self.error_event_factory)
        try:
            await self.sink.publish(error_event_factory(self.root_call_id, cast(dict[str, Any], self.error_info)))
            self.root_error_published = True
        except Exception as sink_exc:  # noqa: BLE001 - record delivery failure while canonical execution finalization continues
            self.sink_failed = True
            logger.warning(
                "Agent chat event sink failed while publishing root error",
                exc_info=True,
                event="chat.event_sink.root_error_publish_failed",
                data={
                    "during": during,
                    "conversation_id": self.conversation_id,
                    "root_call_id": self.root_call_id,
                    **exception_log_data(sink_exc),
                },
            )


def _start_consume_workflow_span(
    *, conversation_id: str, tenant_name: str, agent_id: str | None, root_call_id: str, conversation_run_id: str | None
) -> Any:
    return start_llmobs_span(
        "workflow",
        name="agent_chat.consume",
        ml_app=resolve_ml_app(),
        session_id=conversation_id,
        metadata={
            "conversation_id": conversation_id,
            "tenant_name": tenant_name,
            "agent_id": agent_id,
            "conversation_run_id": conversation_run_id,
        },
        tags={
            "conversation_id": conversation_id,
            "root_call_id": root_call_id,
            "agent_id": agent_id or "",
            "conversation_run_id": conversation_run_id or "",
        },
    )


def _start_progress_heartbeat(
    root_call_id: str, note_progress_func: Callable[[str], Awaitable[None]] | None
) -> tuple[_DetachedProgressHeartbeat | None, asyncio.Task[None] | None]:
    if note_progress_func is None:
        return None, None
    progress_heartbeat = _DetachedProgressHeartbeat(
        root_call_id,
        note_progress_func,
        _detached_progress_heartbeat_seconds(),
    )
    progress_heartbeat_task = asyncio.create_task(
        progress_heartbeat.run(),
        name=f"detached_progress_heartbeat_{root_call_id}",
    )
    return progress_heartbeat, progress_heartbeat_task


async def _with_budget_warning(
    state: _StreamConsumption, event: Any, budget_warning_func: Callable[[], Awaitable[Mapping[str, object] | None]]
) -> Any:
    try:
        budget_warning = await budget_warning_func()
        if budget_warning is not None:
            event = _attach_budget_warning(event, budget_warning)
            state.budget_warning_attached = True
    except Exception as warning_exc:  # noqa: BLE001 - warnings never fail a completed turn
        logger.warning(
            "Failed to project budget warning",
            event="budget_warning.stream_projection_failed",
            data={"conversation_id": state.conversation_id, **exception_log_data(warning_exc)},
            exc_info=True,
        )
    return event


async def _publish_stream_event(state: _StreamConsumption, event: Any, *, variant_event: bool) -> None:
    root_call_id = state.root_call_id
    try:
        # Typed SDKs interpret a plain root END as a successful
        # FinalResponse. Send the existing cancellation lifecycle
        # discriminator first; keep END for raw-stream consumers.
        if (
            not variant_event
            and state.final_status == "cancelled"
            and (is_root_error_event(event, root_call_id) or root_end_cancelled_info(event, root_call_id) is not None)
        ):
            await state.sink.publish(
                run_cancelled_event(state.conversation_id, root_call_id, state.conversation_run_id)
            )
        await state.sink.publish(event)
        if not variant_event and is_root_error_event(event, root_call_id):
            state.root_error_published = True
    except Exception as sink_exc:  # noqa: BLE001 - record delivery failure while canonical execution finalization continues
        state.sink_failed = True
        logger.warning(
            "Agent chat event sink failed",
            exc_info=True,
            event="chat.event_sink.publish_failed",
            data={
                "conversation_id": state.conversation_id,
                "root_call_id": root_call_id,
                **exception_log_data(sink_exc),
            },
        )


async def _consume_stream_event(
    state: _StreamConsumption,
    event: Any,
    *,
    user_id: str | None,
    compare_roots: tuple[str, ...],
    progress_heartbeat: _DetachedProgressHeartbeat | None,
    budget_warning_func: Callable[[], Awaitable[Mapping[str, object] | None]] | None,
) -> None:
    """Record, classify and deliver one event of the consumed stream."""
    root_call_id = state.root_call_id
    if progress_heartbeat is not None:
        progress_heartbeat.observe(event)
    await record_conversation_run_event_markers(
        event=event,
        conversation_id=state.conversation_id,
        user_id=user_id,
        run_id=state.conversation_run_id,
    )
    metadata = event_metadata(event)
    variant_index = metadata.get("variant_index")
    variant_event = (
        type(variant_index) is int
        and 0 <= variant_index < len(compare_roots)
        and event_call_ids(event)[2] == compare_roots[variant_index]
    )
    outcome_root = None if variant_event else root_call_id

    if not variant_event and (terminal_status := root_event_run_status(event, outcome_root)):
        state.final_status, state.error_info = terminal_status
    elif not variant_event and is_foreground_approval_event(event):
        state.final_status = "waiting_for_user"
    if (
        not variant_event
        and state.final_status == "completed"
        and is_root_end_event(event, root_call_id)
        and budget_warning_func is not None
        and not state.budget_warning_attached
    ):
        event = await _with_budget_warning(state, event, budget_warning_func)
    if not state.sink_failed:
        await _publish_stream_event(state, event, variant_event=variant_event)


async def _stop_progress_heartbeat(progress_heartbeat_task: asyncio.Task[None] | None) -> None:
    if progress_heartbeat_task is not None:
        progress_heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await progress_heartbeat_task


async def _publish_compare_terminal_event(state: _StreamConsumption) -> None:
    try:
        if not state.sink_failed and state.final_status == "cancelled":
            await state.sink.publish(
                run_cancelled_event(state.conversation_id, state.root_call_id, state.conversation_run_id)
            )
        elif (
            not state.sink_failed
            and state.final_status == "failed"
            and state.error_info is not None
            and state.error_event_factory is not None
            and not state.root_error_published
        ):
            await state.sink.publish(state.error_event_factory(state.root_call_id, state.error_info))
            state.root_error_published = True
    except Exception as sink_exc:  # noqa: BLE001 - final delivery cannot undo a durable outcome
        state.sink_failed = True
        logger.warning(
            "Compare terminal event sink failed",
            exc_info=True,
            event="chat.event_sink.compare_terminal_failed",
            data={"conversation_id": state.conversation_id, **exception_log_data(sink_exc)},
        )


async def _settle_consumed_run(
    state: _StreamConsumption,
    *,
    run_freshness_task: asyncio.Task[None] | None,
    run_freshness_stop: asyncio.Event,
    compare_roots: tuple[str, ...],
) -> None:
    """Stop the freshness heartbeat, settle the run, and report the turn exactly as the row records it."""
    conversation_run_id = state.conversation_run_id
    await _stop_run_freshness_task(
        run_freshness_task,
        stop_event=run_freshness_stop,
        run_id=conversation_run_id,
    )
    settlement_failure = await settle_conversation_run(
        run_id=conversation_run_id,
        status=state.final_status,
        error_info=state.error_info,
    )
    if settlement_failure is not None:
        # The run settled as failed: report the turn exactly as the row records it.
        state.final_status, state.error_info = "failed", settlement_failure
        if state.error_event_factory is not None and not state.root_error_published and not state.sink_failed:
            await state.publish_root_error("finalization")
    if compare_roots and conversation_run_id is not None and settlement_failure is None:
        settled_run = await ConversationService.get_run(conversation_run_id)
        if settled_run is None or settled_run.status not in {"completed", "failed", "cancelled"}:
            raise RuntimeError("Compare run did not record its actual terminal outcome")
        state.final_status, state.error_info = settled_run.status, settled_run.error_info
        await _publish_compare_terminal_event(state)


async def _release_consumed_run(
    state: _StreamConsumption,
    *,
    lock_lease: RequestLockLease | None,
    schedule_memory: bool,
    user_id: str | None,
    tenant_name: str,
    agent_id: str | None,
) -> None:
    if lock_lease is not None:
        try:
            await lock_lease.release()
        except Exception as e:  # noqa: BLE001 - log lease cleanup failure without replacing the terminal outcome
            logger.warning(
                "Failed to release request lock for detached chat",
                event="chat.detached_run.lock_release_failed",
                data={"conversation_id": state.conversation_id, **exception_log_data(e)},
                exc_info=True,
            )
    if schedule_memory and state.final_status == "completed" and user_id:
        schedule_memory_creation(
            state.conversation_id,
            user_id,
            tenant_name,
            agent_id=agent_id,
        )


def _close_consume_workflow_span(state: _StreamConsumption, workflow_llmobs_handle: Any) -> None:
    if state.final_status == "failed":
        mark_llmobs_span_error(
            span=workflow_llmobs_handle.span,
            error_type=state.error_info.get("error_type") if state.error_info else None,
            error_message=state.error_info.get("error_message") if state.error_info else None,
        )
    try:
        workflow_llmobs_handle.annotate(
            output_data={"final_status": state.final_status},
            tags={
                "root_call_id": state.root_call_id,
                "final_status": state.final_status,
            },
        )
    except Exception as e:  # noqa: BLE001 - optional trace teardown must preserve the completed execution outcome
        logger.warning(
            "LLMObs workflow annotation failed",
            event="chat.llmobs.workflow_annotate_failed",
            data={"conversation_id": state.conversation_id, **exception_log_data(e)},
            exc_info=True,
        )
    try:
        workflow_llmobs_handle.close()
    except Exception as e:  # noqa: BLE001 - optional trace teardown must preserve the completed execution outcome
        logger.warning(
            "LLMObs workflow span close failed",
            event="chat.llmobs.workflow_close_failed",
            data={"conversation_id": state.conversation_id, **exception_log_data(e)},
            exc_info=True,
        )


async def _finish_consumed_stream(
    state: _StreamConsumption, workflow_llmobs_handle: Any, finish_watchdog: Any | None
) -> None:
    """Finish the sink, run the caller's watchdog, then close the workflow span whatever happened."""
    try:
        with contextlib.suppress(Exception):
            await state.sink.finish()
    finally:
        try:
            try:
                if finish_watchdog is not None:
                    await finish_watchdog()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — preserve watchdog failures after recording telemetry
                mark_llmobs_span_error(
                    span=workflow_llmobs_handle.span,
                    error_type=type(e).__name__,
                    error_message=str(e),
                )
                raise
        finally:
            _close_consume_workflow_span(state, workflow_llmobs_handle)


async def consume_agent_chat_stream(
    *,
    event_generator: Any,
    sink: AgentChatEventSink,
    conversation_id: str,
    user_id: str | None,
    tenant_name: str,
    agent_id: str | None,
    root_call_id: str,
    lock_lease: RequestLockLease | None,
    conversation_run_id: str | None,
    schedule_memory: bool = True,
    note_progress_func: Callable[[str], Awaitable[None]] | None = None,
    finish_watchdog: Any | None = None,
    error_event_factory: Callable[[str, JsonObject], Any] | None = None,
    budget_warning_func: Callable[[], Awaitable[Mapping[str, object] | None]] | None = None,
) -> AgentChatConsumptionResult:
    """Consume an agent stream while preserving durable run cleanup.

    Sink delivery is best-effort: a transport failure should not cancel the
    agent run or prevent the assistant turn from being persisted.
    """
    state = _StreamConsumption(
        sink=sink,
        conversation_id=conversation_id,
        root_call_id=root_call_id,
        conversation_run_id=conversation_run_id,
        error_event_factory=error_event_factory,
    )
    lease = current_root_turn()
    compare_roots = lease.response_root_call_ids if lease is not None else ()
    run_freshness_stop = asyncio.Event()
    run_freshness_task: asyncio.Task[None] | None = None
    workflow_llmobs_handle = _start_consume_workflow_span(
        conversation_id=conversation_id,
        tenant_name=tenant_name,
        agent_id=agent_id,
        root_call_id=root_call_id,
        conversation_run_id=conversation_run_id,
    )
    if conversation_run_id is not None:
        run_freshness_task = asyncio.create_task(
            _refresh_conversation_run_until_stopped(run_id=conversation_run_id, stop_event=run_freshness_stop),
            name=f"conversation_run_freshness_{conversation_run_id}",
        )
    progress_heartbeat, progress_heartbeat_task = _start_progress_heartbeat(root_call_id, note_progress_func)
    try:
        # The durable cleanup in this function's ``finally`` (run finalization,
        # lock release, sink finish, ``finish_watchdog``) is guaranteed once
        # consumption is entered. The caller registers the watchdog before
        # invoking this consumer and relies on that guarantee to bare-``raise``
        # without running its own preflight cleanup.
        async with interactive_admission_retry("chat"), contextlib.aclosing(event_generator) as guarded:
            async for event in guarded:
                await _consume_stream_event(
                    state,
                    event,
                    user_id=user_id,
                    compare_roots=compare_roots,
                    progress_heartbeat=progress_heartbeat,
                    budget_warning_func=budget_warning_func,
                )
    except asyncio.CancelledError:
        state.final_status = "cancelled"
        state.error_info = None
        raise
    except Exception as e:  # noqa: BLE001 - persist arbitrary detached execution failures as a terminal outcome
        logger.exception("Detached chat execution failed", event="chat.detached_run.failed")
        state.final_status = "failed"
        state.error_info = enrich_error_info(
            {
                "error_type": redact_text(type(e).__name__, max_chars=256),
                "error_message": redact_text(str(e)),
                "root_call_id": root_call_id,
            },
            exc=e,
            request_id=root_call_id,
        )
        if error_event_factory is not None and not state.sink_failed:
            await state.publish_root_error("terminal")
    finally:
        await _stop_progress_heartbeat(progress_heartbeat_task)
        try:
            try:
                await _settle_consumed_run(
                    state,
                    run_freshness_task=run_freshness_task,
                    run_freshness_stop=run_freshness_stop,
                    compare_roots=compare_roots,
                )
            finally:
                await _release_consumed_run(
                    state,
                    lock_lease=lock_lease,
                    schedule_memory=schedule_memory,
                    user_id=user_id,
                    tenant_name=tenant_name,
                    agent_id=agent_id,
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — preserve finalization failures after recording telemetry
            mark_llmobs_span_error(
                span=workflow_llmobs_handle.span,
                error_type=type(e).__name__,
                error_message=str(e),
            )
            raise
        finally:
            await _finish_consumed_stream(state, workflow_llmobs_handle, finish_watchdog)

    return AgentChatConsumptionResult(
        status=state.final_status, error_info=state.error_info, sink_failed=state.sink_failed
    )


async def resolve_agent_db_id_by_name_or_id(agent_ref: str) -> str | None:
    """Resolve a configured agent id/name without importing API endpoint helpers."""
    db = await get_database()
    agent = await AgentDefinitionStore(db).get_agent(agent_ref)
    if agent is not None:
        return agent.id
    agents = await AgentCatalogStore(db).list_agents()
    for candidate in agents:
        if candidate.name == agent_ref:
            return candidate.id
    return None
