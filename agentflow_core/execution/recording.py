# pyright: reportArgumentType=false
"""
Execution service for managing tool calls, agent executions, and metrics.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy.exc import IntegrityError

from agentflow_core.agent_chat_error_classifier import classification_from_error_info
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database._sqlstate import (
    PG_FOREIGN_KEY_VIOLATION,
    constraint_name,
    is_conversation_part_seq_collision,
    sqlstate,
)
from agentflow_core.database.base import (
    AGENT_REASONING_PART_TYPE,
    AGENT_TEXT_PART_TYPE,
    TRACE_PHASE_REQUEST_PART_TYPE,
    TRACE_PHASE_RESPONSE_PART_TYPE,
    ConversationPartData,
    ExecutionMetricData,
)
from agentflow_core.database.connection import get_database, resolved_tenant_name
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.execution_metric_store import ExecutionMetricStore
from agentflow_core.execution_contract import (
    TERMINAL_OUTCOME_USER_STOPPED,
    ExecutionType,
    build_execution_part_id,
    build_execution_response_part_id,
    is_execution_request_part_type,
    is_pending_status,
    is_terminal_status,
    validate_execution_status,
)
from agentflow_core.job_control.background_result import background_result_extra_metadata, background_result_output_data
from agentflow_core.job_control.settlements import cancelled_job_settlement_in_session
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.trace_payloads import TracePhasePayloadWrite
from agentflow_core.utils.datetime_utils import as_utc_aware, utc_now_aware
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.json_types import JsonObject, json_object_arg
from agentflow_core.utils.loop_local import LoopKeyed

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentflow_core.models.executable import ExecutionMetrics

logger = get_logger()

# Awaiting writers retain their lock; idle conversations and closed loops are not retained.
_TRACE_WRITE_LOCKS: LoopKeyed[tuple[str | None, str], asyncio.Lock] = LoopKeyed(asyncio.Lock)


def _trace_write_lock(conversation_id: str) -> asyncio.Lock:
    return _TRACE_WRITE_LOCKS.get((resolved_tenant_name(), conversation_id))


_AGENT_TRANSCRIPT_TRACE_CONFIG = {
    AGENT_TEXT_PART_TYPE: {
        "phase_name": "text_output",
        "label": "Text output",
        "content_type": "text",
    },
    AGENT_REASONING_PART_TYPE: {
        "phase_name": "reasoning_output",
        "label": "Reasoning output",
        "content_type": "reasoning",
    },
}


def _database_datetime(value: datetime | None, field_name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a datetime")
    return as_utc_aware(value)


def _optional_seq_arg(seq: int | None) -> int | None:
    if seq is None:
        return None
    if type(seq) is not int:
        raise ValueError("seq must be an int")
    return seq


def _agent_transcript_display_metadata(part_type: str) -> dict[str, Any]:
    config = _AGENT_TRANSCRIPT_TRACE_CONFIG[part_type]
    return {
        "label": config["label"],
        "display_name": config["label"],
        "content_type": config["content_type"],
        "show_in_panel": False,
    }


def _agent_transcript_extra_metadata(part_type: str, extra_metadata: dict[str, Any] | None) -> dict[str, Any]:
    config = _AGENT_TRANSCRIPT_TRACE_CONFIG[part_type]
    return {
        **json_object_arg(extra_metadata, "extra_metadata"),
        "trace_transcript": True,
        "trace_phase_name": config["phase_name"],
    }


def _same_agent_segment(existing: ConversationPartData, expected: ConversationPartData) -> bool:
    return (
        existing.conversation_id == expected.conversation_id
        and existing.part_type == expected.part_type
        and existing.seq == expected.seq
        and existing.content == expected.content
    )


def _log_seq_collision(part: ConversationPartData, *, operation: str) -> None:
    logger.error(
        f"{operation} hit a duplicate conversation seq={part.seq} for part_id={part.id!r}; "
        "the writer emitted a seq outside a block it owns",
        event="conversation.seq_collision",
        data={
            "conversation_id": part.conversation_id,
            "seq": part.seq,
            "part_id": part.id,
            "part_type": part.part_type,
            "operation": operation,
        },
    )


async def _create_conversation_part(
    part: ConversationPartData,
    *,
    operation: str,
    session: Any | None = None,
) -> ConversationPartData:
    """Insert a part at its writer-owned seq.

    A seq collision is an ownership bug in the writer, so it is logged and
    raised; only an idempotent replay of the very same part is a no-op.
    """
    db = await get_database()
    try:
        if session is None:
            return await ConversationPartStore(db).create_conversation_part(part)
        async with session.begin_nested():
            return await ConversationPartStore(db).create_conversation_part(part, session=session)
    except IntegrityError as exc:
        if not is_conversation_part_seq_collision(exc):
            raise

        if session is None:
            existing = await ConversationPartReadStore(db).get_conversation_part(part.id)
        else:
            existing = await ConversationPartReadStore(db).get_conversation_part(part.id, session=session)
        if existing is not None and _same_agent_segment(existing, part):
            logger.debug(f"{operation} idempotent no-op after seq collision (part_id={part.id!r})")
            return existing
        _log_seq_collision(part, operation=operation)
        raise


def _validate_trace_phase_identity(
    *,
    status: str,
    conversation_id: str,
    call_id: str,
    parent_call_id: str | None,
    root_call_id: str | None,
    phase_name: str,
    label: str,
) -> None:
    validate_execution_status(status)
    if not is_terminal_status(status):
        raise ValueError(f"Trace phase persistence requires a terminal status, got {status!r}")
    if not isinstance(conversation_id, str) or not conversation_id:
        raise ValueError("conversation_id must be a non-empty string")
    if not isinstance(call_id, str) or not call_id:
        raise ValueError("call_id must be a non-empty string")
    if parent_call_id is not None and (not isinstance(parent_call_id, str) or not parent_call_id):
        raise ValueError("parent_call_id must be a non-empty string when provided")
    if root_call_id is not None and (not isinstance(root_call_id, str) or not root_call_id):
        raise ValueError("root_call_id must be a non-empty string when provided")
    if not isinstance(phase_name, str) or not phase_name:
        raise ValueError("phase_name must be a non-empty string")
    if not isinstance(label, str) or not label:
        raise ValueError("label must be a non-empty string")


def _trace_phase_seqs(seq: int, response_seq: int | None) -> tuple[int, int]:
    """Return the requested (request, response) seqs; the response defaults to the next seq."""
    request_seq = _optional_seq_arg(seq)
    if request_seq is None:
        raise ValueError("seq is required")
    response_seq_value = _optional_seq_arg(response_seq)
    if response_seq_value is None:
        response_seq_value = request_seq + 1
    if response_seq_value <= request_seq:
        raise ValueError("response_seq must be greater than seq")
    return request_seq, response_seq_value


def _trace_phase_metadata(
    phase_name: str,
    label: str,
    extra_metadata: dict[str, Any] | None,
    display_metadata: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the (extra, display) metadata that keeps a trace phase out of the timeline and panel."""
    phase_extra_metadata = json_object_arg(extra_metadata, "extra_metadata")
    phase_display_metadata = json_object_arg(display_metadata, "display_metadata")
    metadata = {
        **phase_extra_metadata,
        "content_type": "json",
        "show_in_timeline": False,
        "show_in_panel": False,
        "trace_phase": True,
        "phase_name": phase_name,
    }
    display = {
        **phase_display_metadata,
        "label": label,
        "display_name": label,
        "content_type": "json",
        "show_in_timeline": False,
        "show_in_panel": False,
    }
    return metadata, display


async def _upsert_trace_phase_response(
    db: Any,
    session: Any,
    *,
    response_part_id: str,
    response_seq: int,
    conversation_id: str,
    call_id: str,
    parent_call_id: str | None,
    root_call_id: str | None,
    phase_name: str,
    status: str,
    completed: datetime,
    duration_ms: int,
    metadata: dict[str, Any],
) -> ConversationPartData:
    """Update the trace phase's response row in ``session``, creating it when absent."""
    existing_response = await ConversationPartStore(db).update_conversation_part(
        response_part_id,
        {
            "seq": response_seq,
            "output_data": None,
            "error_info": None,
            "status": status,
            "completed_at": completed,
            "duration_ms": duration_ms,
            "extra_metadata": metadata,
        },
        bump_conversation_activity=True,
        bump_replay_version=True,
        session=session,
    )
    if existing_response is not None:
        return existing_response
    return await _create_conversation_part(
        ConversationPartData(
            id=response_part_id,
            conversation_id=conversation_id,
            part_type=TRACE_PHASE_RESPONSE_PART_TYPE,
            seq=response_seq,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            tool_name=phase_name,
            output_data=None,
            error_info=None,
            status=status,
            started_at=completed,
            completed_at=completed,
            duration_ms=duration_ms,
            extra_metadata=metadata,
        ),
        operation="ExecutionService.record_trace_phase.response",
        session=session,
    )


EXECUTION_METRICS_CONVERSATION_FK = "execution_metrics_conversation_id_fkey"


class ExecutionService:
    """Service for managing tool/sub-agent executions and metrics.

    All execution records are persisted to the conversation_parts table.
    """

    @staticmethod
    async def log_execution_metrics(
        call_id: str,
        conversation_id: str,
        execution_type: ExecutionType,
        metrics: ExecutionMetrics,
    ) -> ExecutionMetricData | None:
        """Log execution metrics for a call."""
        custom_metrics = dict(metrics.custom_metrics or {})
        if execution_type == ExecutionType.AGENT:
            required_keys = (
                "primary_model",
                "primary_total_tokens",
                "primary_context_window_size",
                "primary_context_usage_percentage",
            )
            missing_keys = [k for k in required_keys if custom_metrics.get(k) is None]
            if missing_keys:
                logger.warning(
                    f"Missing primary custom metrics for call_id={call_id}: {missing_keys} "
                    "— metric row will be persisted without them",
                    event="execution.metrics.primary_missing",
                )

        metric_data = ExecutionMetricData(
            id=f"metric_{uuid.uuid4().hex[:12]}",
            call_id=call_id,
            conversation_id=conversation_id,
            execution_type=execution_type,
            total_tokens=metrics.total_tokens,
            input_tokens=metrics.input_tokens,
            output_tokens=metrics.output_tokens,
            total_cost=metrics.total_cost,
            llm_calls=metrics.llm_calls,
            models_used=metrics.models_used,
            duration_ms=int(metrics.duration * 1000) if metrics.duration else None,
            success=metrics.success,
            error_type=metrics.error_type,
            error_message=metrics.error_message,
            custom_metrics=metrics.custom_metrics,
            timestamp=utc_now_aware(),
        )
        db = await get_database()
        store = ExecutionMetricStore(db)
        try:
            return await store.create_execution_metric(metric_data)
        except IntegrityError as exc:
            if (
                sqlstate(exc) != PG_FOREIGN_KEY_VIOLATION
                or constraint_name(exc) != EXECUTION_METRICS_CONVERSATION_FK
                or await ConversationGrantStore(db).conversation_exists(conversation_id)
            ):
                raise
        # The conversation was deleted while this call was still running. Deletion keeps spend audit rows with
        # their conversation link nulled (FK ``ON DELETE SET NULL``); a row written afterwards keeps the same shape.
        logger.info(
            f"Conversation {conversation_id} was deleted before metrics for call {call_id} were recorded; "
            "keeping the metrics without a conversation link",
            event="execution.metrics.conversation_deleted",
            data={"call_id": call_id, "conversation_id": conversation_id, "execution_type": execution_type.value},
        )
        return await store.create_execution_metric(metric_data.model_copy(update={"conversation_id": None}))

    @staticmethod
    async def get_execution_metrics(call_id: str) -> list[ExecutionMetricData]:
        """Get all metrics for an execution."""
        db = await get_database()
        return await ExecutionMetricStore(db).get_execution_metrics(call_id)

    @staticmethod
    async def get_conversation_metrics(
        conversation_id: str, *, call_ids: list[str] | None = None
    ) -> list[ExecutionMetricData]:
        """Get all metrics for a conversation."""
        db = await get_database()
        return await ExecutionMetricStore(db).get_conversation_metrics(conversation_id, call_ids=call_ids)

    # ── conversation_parts write methods ──

    @staticmethod
    async def start_execution_part(
        call_id: str,
        conversation_id: str,
        tool_name: str,
        part_type: str,
        input_data: JsonObject,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        *,
        seq: int,
        display_metadata: JsonObject | None = None,
        status: str = "running",
        extra_metadata: JsonObject | None = None,
    ) -> ConversationPartData:
        """Write an execution request row to conversation_parts with the supplied status."""
        if not is_execution_request_part_type(part_type):
            raise ValueError(f"Unsupported execution request part_type: {part_type}")
        validate_execution_status(status)
        if not is_pending_status(status):
            raise ValueError(f"Execution start requires a pending status, got {status!r}")
        return await _create_conversation_part(
            ConversationPartData(
                id=build_execution_part_id(conversation_id, call_id),
                conversation_id=conversation_id,
                part_type=part_type,
                seq=seq,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id or call_id,
                tool_name=tool_name,
                input_data=input_data,
                status=status,
                display_metadata=json_object_arg(display_metadata, "display_metadata"),
                extra_metadata=json_object_arg(extra_metadata, "extra_metadata"),
                started_at=utc_now_aware(),
            ),
            operation="start_execution_part",
        )

    @staticmethod
    async def begin_queued_execution_part(
        part_id: str,
        *,
        started_at: datetime,
    ) -> ConversationPartData | None:
        """Move a queued execution row to ``running`` at the instant it starts.

        A non-blocking tool or sub-agent writes its request row when the call
        is *dispatched*, so ``started_at`` is queue-entry time. The batch
        worker only claims the job on its next poll, and defers it entirely
        while background task capacity is full — so the wait is bounded by
        nothing. ``duration_ms`` is derived from ``completed_at - started_at``,
        which made every background execution's duration the wait plus the
        work, dominated by the wait.

        Restamping here makes ``duration_ms`` the work. The wait is not
        discarded: ``queued_at`` and ``queued_ms`` go onto the row's
        ``extra_metadata``, which the conversation trace payload already
        carries, so a queue backlog is visible as a queue backlog instead of
        disguised as a slow tool.
        """
        run_started_at = _database_datetime(started_at, "started_at")
        if run_started_at is None:
            raise ValueError("started_at is required")
        db = await get_database()
        part = await ConversationPartReadStore(db).get_conversation_part(part_id)
        if part is None:
            return None
        if not is_pending_status(part.status):
            # Cancellation can settle a row while its job is still claimable.
            # Overwriting ``started_at`` on a row that already reached a
            # terminal state would rewrite a finished execution's duration, so
            # the lost race ends here rather than in the row.
            logger.warning(
                f"Skipping run stamp for execution part {part_id!r}: status is {part.status!r}, not pending",
                event="execution.run_stamp.not_pending",
            )
            return None
        if part.started_at is None:
            raise ValueError(f"Queued execution part {part_id!r} has no started_at to measure the wait from")
        return await ConversationPartStore(db).update_conversation_part(
            part_id,
            {
                "status": "running",
                "started_at": run_started_at,
                "extra_metadata": {
                    **part.extra_metadata,
                    "queued_at": part.started_at.isoformat(),
                    "queued_ms": max(0, int((run_started_at - part.started_at).total_seconds() * 1000)),
                },
            },
            bump_conversation_activity=True,
        )

    @staticmethod
    async def update_execution_part_progress(
        part_id: str,
        output_data: JsonObject,
    ) -> ConversationPartData | None:
        """Update live output for a still-running execution request row.

        Terminal tool output is written to the deterministic response row by
        ``complete_execution_part``. Long-running tools can use this request-row
        field for UI progress while the response row does not exist yet.
        """
        db = await get_database()
        return await ConversationPartStore(db).update_conversation_part(
            part_id,
            {"output_data": output_data},
            bump_conversation_activity=True,
        )

    @staticmethod
    async def begin_approved_execution_part(
        part_id: str,
        *,
        started_at: datetime,
        approval_requested_at: datetime,
    ) -> ConversationPartData | None:
        """Restamp an execution row's start to the instant its approval gate resolved.

        An approval-gated executable writes its request row when the call is
        dispatched, and only then asks a human. The gate is a strict prefix of
        the work — ``Tool._do`` runs it before it touches the wrapped function,
        and the tool executor runs it before it builds a sub-agent runner — so
        everything between the request row's ``started_at`` and the approver's
        answer is think-time. ``duration_ms`` is derived from
        ``completed_at - started_at``, which made a 200ms tool read as however
        long its approver took to click.

        Restamping here makes ``duration_ms`` the work. The wait is not
        discarded: ``approval_requested_at`` and ``approval_wait_ms`` go onto
        the row's ``extra_metadata``, which the conversation trace payload
        already carries, so a slow approver is visible as a slow approver
        instead of disguised as a slow tool. A denied, timed-out, or cancelled
        gate is restamped the same way — no work ran, so the row reports the
        work it did (none) and names the wait that actually happened.
        """
        run_started_at = _database_datetime(started_at, "started_at")
        if run_started_at is None:
            raise ValueError("started_at is required")
        requested_at = _database_datetime(approval_requested_at, "approval_requested_at")
        if requested_at is None:
            raise ValueError("approval_requested_at is required")
        db = await get_database()
        part = await ConversationPartReadStore(db).get_conversation_part(part_id)
        if part is None:
            return None
        if not is_pending_status(part.status):
            # Cancellation can settle a row while its approval is still
            # outstanding. Overwriting ``started_at`` on a row that already
            # reached a terminal state would rewrite a finished execution's
            # duration, so the lost race ends here rather than in the row.
            logger.warning(
                f"Skipping approval start stamp for execution part {part_id!r}: status is {part.status!r}, not pending",
                event="execution.approval_stamp.not_pending",
            )
            return None
        return await ConversationPartStore(db).update_conversation_part(
            part_id,
            {
                "started_at": run_started_at,
                "extra_metadata": {
                    **part.extra_metadata,
                    "approval_requested_at": requested_at.isoformat(),
                    "approval_wait_ms": max(0, int((run_started_at - requested_at).total_seconds() * 1000)),
                },
            },
            bump_conversation_activity=True,
        )

    @staticmethod
    async def complete_cancelled_job_in_session(
        session: AsyncSession, *, job_id: str, user_id: str | None, metadata: dict[str, Any], conversation_id: str
    ) -> datetime | None:
        """Record a cancellation only while the job owns its retained transcript target."""
        config = metadata["config"]
        result = {"cancelled": True, "status": "cancelled", "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}

        async with cancelled_job_settlement_in_session(
            session, job_id=job_id, owner_id=user_id, metadata=metadata
        ) as completed_at:
            if completed_at is None:
                logger.warning(
                    "Cancelled background job has no retained transcript target",
                    event="batch.cancelled_source_target_missing",
                    data={"job_id": job_id, "conversation_id": conversation_id, "call_id": config["tool_call_id"]},
                )
            else:
                await ExecutionService.complete_execution_part(
                    part_id=build_execution_part_id(conversation_id, config["tool_call_id"]),
                    output_data=background_result_output_data(result),
                    status="cancelled",
                    extra_metadata=background_result_extra_metadata(result),
                    session=session,
                    completed_at=completed_at,
                )
        return completed_at

    @staticmethod
    async def complete_execution_part(
        part_id: str,
        output_data: JsonObject | None = None,
        error_info: JsonObject | None = None,
        status: str = "completed",
        seq: int | None = None,
        extra_metadata: JsonObject | None = None,
        *,
        completed_at: datetime | None = None,
        session: Any | None = None,
    ) -> ConversationPartData | None:
        """Finalize an execution request row and persist a terminal response row.

        The request UPDATE and response UPSERT commit in a single
        transaction via ``ConversationPartStore.complete_execution_part_atomic`` so a
        connection drop mid-completion can never leave a request marked
        ``completed`` without a matching response row.

        ``completed_at`` is when the work actually finished. A caller that
        completes inline finishes as it calls, so omitting it is correct there.
        A caller that writes the row later — the tool executor outboxes it,
        stale-job recovery settles a crashed worker's row on a sweep that may
        run up to a full lease after the fact — must pass the real instant, or
        the row's ``duration_ms`` silently absorbs the gap.
        """
        validate_execution_status(status)
        if not is_terminal_status(status):
            raise ValueError(f"Execution completion requires a terminal status, got {status!r}")
        db = await get_database()
        # ``conversation_parts`` timestamps are ``timestamp without time zone``.
        # Recovery reads its instant off a ``TIMESTAMPTZ`` column, so normalize
        # before the subtraction that derives ``duration_ms``.
        completed_at = _database_datetime(completed_at, "completed_at")
        if completed_at is None:
            completed_at = utc_now_aware()

        response_part_id = build_execution_response_part_id(part_id)
        request_updates: dict[str, Any] = {
            "status": status,
            "completed_at": completed_at,
        }
        response_updates: dict[str, Any] = {
            "output_data": output_data,
            "error_info": error_info,
            "status": status,
            "completed_at": completed_at,
        }
        response_seq = _optional_seq_arg(seq)
        if response_seq is not None:
            response_updates["seq"] = response_seq
        if extra_metadata is not None:
            response_updates["extra_metadata"] = json_object_arg(extra_metadata, "extra_metadata")

        complete_kwargs: dict[str, Any] = {
            "request_part_id": part_id,
            "response_part_id": response_part_id,
            "request_updates": request_updates,
            "response_updates": response_updates,
        }
        if session is not None:
            complete_kwargs["session"] = session
        try:
            return await ConversationPartStore(db).complete_execution_part_atomic(**complete_kwargs)
        except IntegrityError as exc:
            if response_seq is not None and is_conversation_part_seq_collision(exc):
                logger.error(
                    f"ExecutionService.complete_execution_part hit a duplicate conversation seq={response_seq} "
                    f"for part_id={response_part_id!r}; the writer emitted a seq outside a block it owns",
                    event="conversation.seq_collision",
                    data={
                        "seq": response_seq,
                        "part_id": response_part_id,
                        "operation": "ExecutionService.complete_execution_part",
                    },
                )
            raise

    @staticmethod
    async def record_agent_text_segment(
        conversation_id: str,
        call_id: str,
        parent_call_id: str | None,
        root_call_id: str | None,
        content: str,
        seq: int,
        extra_metadata: JsonObject | None = None,
        part_id: str | None = None,
        status: str | None = None,
        started_at: datetime | None = None,
        completed_at: datetime | None = None,
        *,
        session: Any | None = None,
    ) -> ConversationPartData:
        """Write a visible assistant text segment as a conversation_part."""
        generated_part_id = part_id or f"seg_{uuid.uuid4().hex[:12]}"
        return await _create_conversation_part(
            ConversationPartData(
                id=generated_part_id,
                conversation_id=conversation_id,
                part_type=AGENT_TEXT_PART_TYPE,
                seq=seq,
                content=content,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                started_at=_database_datetime(started_at, "started_at") or utc_now_aware(),
                completed_at=_database_datetime(completed_at, "completed_at"),
                display_metadata=_agent_transcript_display_metadata(AGENT_TEXT_PART_TYPE),
                extra_metadata=_agent_transcript_extra_metadata(AGENT_TEXT_PART_TYPE, extra_metadata),
                status=status,
            ),
            operation="record_agent_text_segment",
            session=session,
        )

    @staticmethod
    async def record_agent_reasoning_segment(
        conversation_id: str,
        call_id: str,
        parent_call_id: str | None,
        root_call_id: str | None,
        content: str,
        seq: int,
        extra_metadata: JsonObject | None = None,
        part_id: str | None = None,
        started_at: datetime | None = None,
        completed_at: datetime | None = None,
        *,
        session: Any | None = None,
    ) -> ConversationPartData:
        """Write a reasoning-summary segment as a first-class conversation_part."""
        generated_part_id = part_id or f"seg_{uuid.uuid4().hex[:12]}"
        persisted_started_at = _database_datetime(started_at, "started_at") or utc_now_aware()
        persisted_completed_at = _database_datetime(completed_at, "completed_at")
        return await _create_conversation_part(
            ConversationPartData(
                id=generated_part_id,
                conversation_id=conversation_id,
                part_type=AGENT_REASONING_PART_TYPE,
                seq=seq,
                content=content,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                started_at=persisted_started_at,
                completed_at=persisted_completed_at,
                display_metadata=_agent_transcript_display_metadata(AGENT_REASONING_PART_TYPE),
                extra_metadata=_agent_transcript_extra_metadata(AGENT_REASONING_PART_TYPE, extra_metadata),
            ),
            operation="record_agent_reasoning_segment",
            session=session,
        )

    @staticmethod
    async def begin_assistant_message_state(
        *,
        conversation_id: str,
        call_id: str,
        parent_call_id: str | None,
        root_call_id: str | None,
        seq: int,
        part_id: str,
        content: str = "",
        extra_metadata: JsonObject | None = None,
        started_at: datetime | None = None,
        stream_state: str = "streaming",
    ) -> ConversationPartData:
        """Create the durable row for a streaming assistant message.

        This row is updated as visible deltas are emitted, so refresh/recovery
        can show the last checkpoint even if generation fails mid-stream.
        """
        metadata = {
            "content_type": "text",
            "stream_state": stream_state,
            "partial": True,
            **json_object_arg(extra_metadata, "extra_metadata"),
        }
        return await ExecutionService.record_agent_text_segment(
            conversation_id=conversation_id,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            content=content,
            seq=seq,
            extra_metadata=metadata,
            part_id=part_id,
            status=stream_state,
            started_at=started_at,
        )

    @staticmethod
    async def checkpoint_assistant_message_state(
        *,
        part_id: str,
        content: str,
        stream_state: str = "streaming",
        error_info: JsonObject | None = None,
        extra_metadata: JsonObject | None = None,
        completed_at: datetime | None = None,
    ) -> ConversationPartData | None:
        """Update the durable streaming assistant row with the latest state."""
        db = await get_database()
        metadata: dict[str, Any] = _agent_transcript_extra_metadata(
            AGENT_TEXT_PART_TYPE,
            {
                "content_type": "text",
                "stream_state": stream_state,
                "partial": stream_state in {"streaming", "failed_partial", "cancelled_partial"},
                **json_object_arg(extra_metadata, "extra_metadata"),
            },
        )
        updates: dict[str, Any] = {
            "content": content,
            "status": stream_state,
            "display_metadata": _agent_transcript_display_metadata(AGENT_TEXT_PART_TYPE),
            "extra_metadata": metadata,
        }
        if error_info is not None:
            updates["error_info"] = error_info
            metadata["is_error"] = stream_state == "failed_partial"
            metadata["error_type"] = error_info.get("error_type")
            metadata["error_message"] = error_info.get("error_message")
            metadata.update(classification_from_error_info(error_info))
        if stream_state in {"completed", "failed_partial", "cancelled_partial"}:
            updates["completed_at"] = _database_datetime(completed_at, "completed_at") or utc_now_aware()
        return await ConversationPartStore(db).update_conversation_part(
            part_id,
            updates,
            bump_conversation_activity=True,
            bump_replay_version=stream_state != "streaming",
            bump_structural_version=False,
        )

    @staticmethod
    async def record_trace_phase(
        *,
        conversation_id: str,
        call_id: str,
        parent_call_id: str | None,
        root_call_id: str | None,
        phase_name: str,
        label: str,
        seq: int,
        response_seq: int | None = None,
        started_at: datetime,
        completed_at: datetime,
        input_data: JsonObject | None = None,
        output_data: JsonObject | None = None,
        error_info: JsonObject | None = None,
        status: str = "completed",
        display_metadata: JsonObject | None = None,
        extra_metadata: JsonObject | None = None,
        session: AsyncSession | None = None,
    ) -> ConversationPartData:
        """Persist a completed diagnostic phase as trace-only request/response rows.

        A caller that passes ``session`` commits the rows and notifies the conversation stream after its commit.
        """
        _validate_trace_phase_identity(
            status=status,
            conversation_id=conversation_id,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            phase_name=phase_name,
            label=label,
        )
        request_seq, response_seq_value = _trace_phase_seqs(seq, response_seq)
        started = _database_datetime(started_at, "started_at") or utc_now_aware()
        completed = _database_datetime(completed_at, "completed_at") or utc_now_aware()
        request_input = json_object_arg(input_data, "input_data")
        response_output = json_object_arg(output_data, "output_data")
        response_error = json_object_arg(error_info, "error_info") if error_info is not None else None
        metadata, display = _trace_phase_metadata(phase_name, label, extra_metadata, display_metadata)
        duration_ms = max(0, int((completed - started).total_seconds() * 1000))

        request_part_id = build_execution_part_id(conversation_id, call_id)
        response_part_id = build_execution_response_part_id(request_part_id)
        db = await get_database()
        trace_payloads = [
            TracePhasePayloadWrite(part_id=request_part_id, payload={"input_data": request_input}, created_at=started),
            TracePhasePayloadWrite(
                part_id=response_part_id,
                payload={"output_data": response_output, "error_info": response_error},
                created_at=completed,
            ),
        ]
        request_updates = {
            "part_type": TRACE_PHASE_REQUEST_PART_TYPE,
            "seq": request_seq,
            "call_id": call_id,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id,
            "tool_name": phase_name,
            "input_data": None,
            "status": status,
            "display_metadata": display,
            "extra_metadata": metadata,
            "started_at": started,
            "completed_at": completed,
            "duration_ms": duration_ms,
        }
        # These transactions serialize on the conversation row in PostgreSQL. Queue this
        # process's writers before they consume admission permits and physical connections.
        async with _trace_write_lock(conversation_id), write_scope(db, session) as write_session:
            existing_request = await ConversationPartStore(db).update_conversation_part(
                request_part_id,
                request_updates,
                bump_conversation_activity=False,
                bump_replay_version=False,
                session=write_session,
            )
            persisted_request_seq = request_seq
            if existing_request is None:
                request_part = await _create_conversation_part(
                    ConversationPartData(
                        id=request_part_id,
                        conversation_id=conversation_id,
                        part_type=TRACE_PHASE_REQUEST_PART_TYPE,
                        seq=request_seq,
                        call_id=call_id,
                        parent_call_id=parent_call_id,
                        root_call_id=root_call_id,
                        tool_name=phase_name,
                        input_data=None,
                        status=status,
                        started_at=started,
                        completed_at=completed,
                        duration_ms=duration_ms,
                        display_metadata=display,
                        extra_metadata=metadata,
                    ),
                    operation="ExecutionService.record_trace_phase.request",
                    session=write_session,
                )
                persisted_request_seq = request_part.seq
            else:
                persisted_request_seq = existing_request.seq

            response_result = await _upsert_trace_phase_response(
                db,
                write_session,
                response_part_id=response_part_id,
                response_seq=max(response_seq_value, persisted_request_seq + 1),
                conversation_id=conversation_id,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                phase_name=phase_name,
                status=status,
                completed=completed,
                duration_ms=duration_ms,
                metadata=metadata,
            )
            await ConversationPartStore(db).upsert_trace_phase_payloads(trace_payloads, session=write_session)
        if session is None:
            await notify_conversation_stream_changed(conversation_id)
        return response_result

    @staticmethod
    async def supersede_assistant_message_state(part_id: str) -> ConversationPartData | None:
        """Soft-replace a durable assistant-message row via ``replaced_at``.

        A rejected draft or retried attempt may already have written a row. Setting ``replaced_at`` drops it from
        the single ``active_parts_filter()`` chokepoint both the active-view read and the parts-stats read funnel
        through, so the rejected text never reaches the timeline join, cursor, or recovery.
        """
        db = await get_database()
        return await ConversationPartStore(db).update_conversation_part(
            part_id, {"replaced_at": utc_now_aware()}, bump_conversation_activity=True
        )

    @staticmethod
    async def record_interaction_event(
        conversation_id: str,
        call_id: str,
        root_call_id: str | None,
        event_type: str,
        payload: JsonObject | None,
        seq: int,
        *,
        part_id: str | None = None,
        parent_call_id: str | None = None,
        background: bool = False,
        extra_metadata: JsonObject | None = None,
    ) -> ConversationPartData:
        """Persist a user-interaction event as a timeline-only agent part.

        Approval/question events are already represented in the stream. This
        helper records the durable projection in ``conversation_parts`` using
        the metadata keys consumed by ``TimelineService``.
        """
        if not event_type:
            raise ValueError("event_type is required")

        metadata: dict[str, Any] = {
            "interaction_event_type": event_type,
            "interaction_payload": json_object_arg(payload, "payload"),
        }
        if background:
            metadata["background"] = True
        metadata.update(json_object_arg(extra_metadata, "extra_metadata"))

        generated_part_id = part_id or f"interaction_{uuid.uuid4().hex[:12]}"
        return await _create_conversation_part(
            ConversationPartData(
                id=generated_part_id,
                conversation_id=conversation_id,
                part_type=AGENT_TEXT_PART_TYPE,
                seq=seq,
                content="",
                call_id=call_id,
                parent_call_id=parent_call_id if parent_call_id is not None else call_id,
                root_call_id=root_call_id,
                started_at=utc_now_aware(),
                extra_metadata=metadata,
            ),
            operation="record_interaction_event",
        )

    @staticmethod
    async def record_delegated_query(
        conversation_id: str,
        parent_call_id: str,
        root_call_id: str | None,
        content: str,
        seq: int,
        started_at: datetime,
        user_turn_metadata: JsonObject | None = None,
    ) -> ConversationPartData:
        """Write the delegated query as a user part inside a sub-agent scope.

        ``started_at`` is supplied by the caller rather than read from the clock
        here so the dispatching run can stamp its live message from the very
        same instant this row records. Any divergence would make the live
        delegated turn and its scoped rebuild render different bytes.
        """
        part_id = f"dq_{uuid.uuid4().hex[:12]}"
        return await _create_conversation_part(
            ConversationPartData(
                id=part_id,
                conversation_id=conversation_id,
                part_type="user",
                seq=seq,
                content=content,
                enrichment_data=user_turn_metadata,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                started_at=as_utc_aware(started_at),
            ),
            operation="record_delegated_query",
        )
