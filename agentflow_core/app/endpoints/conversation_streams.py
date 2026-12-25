"""Conversation snapshots, resume cursors and change streams."""

from __future__ import annotations

import asyncio
from bisect import bisect_left
from collections.abc import AsyncGenerator, Awaitable
from contextlib import aclosing
import time
from typing import Annotated, Any, TypeVar

from fastapi import APIRouter, Depends, Header, Path, Query
from fastapi.responses import StreamingResponse

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.conversations.budget_warning_service import (
    BudgetWarningPayload,
    list_for_viewer as list_budget_warnings_for_viewer,
)
from agentflow_core.app.endpoints import conversation_stream_projection as stream_projection
from agentflow_core.app.endpoints.conversation_changes import conversation_change_events, conversation_revision
from agentflow_core.app.endpoints.conversation_principal import get_conversation_principal
from agentflow_core.app.endpoints.conversation_views import (
    _attention_status_from_active_markers,
    _build_timeline_from_parts,
    _conversation_marker_to_response,
    _conversation_metadata_payload,
    _timeline_approval_states,
    _to_iso,
    conversation_run_to_response,
)
from agentflow_core.app.endpoints.detached_stream import (
    detached_run_subscriber_attached,
    detached_run_subscriber_detached,
    detached_run_subscriber_refresh,
)
from agentflow_core.app.endpoints.sse_event_shapes import (
    CONVERSATION_STREAM_RECOVERY_MODE,
    conversation_stream_complete_event,
)
from agentflow_core.app.schemas.conversation_stream import (
    CONVERSATION_STREAM_RESPONSES,
    ConversationStreamEvent,
)
from agentflow_core.app.sse_admission import acquire_sse_slot_or_503
from agentflow_core.citations.egress import expand_visible_citation_parts
from agentflow_core.conversation_access import verify_conversation_access
from agentflow_core.conversation_management.conversation_service import ConversationService, is_stale_conversation_run
from agentflow_core.conversations.conversation_tail_projection import incremental_tail_parts, tail_scope
from agentflow_core.database.attachment_store import AttachmentStore
from agentflow_core.database.base import (
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    CONVERSATION_RUN_OPEN_STATUSES,
    ConversationData,
    ConversationMarkerData,
    ConversationRunData,
)
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_recovery import (
    ConversationChangeToken,
    ConversationRecoverySource,
    ConversationStreamStore,
    get_conversation_recovery_source,
)
from agentflow_core.database.conversation_stream_notifications import (
    ConversationStreamWakeCursor,
    capture_conversation_stream_wake_cursor,
    wait_for_conversation_stream_change,
)
from agentflow_core.database.conversation_stream_signatures import pending_execution_signature
from agentflow_core.error_codes import ErrorCode
from agentflow_core.guardrails.settlement import recover_stale_settlements, run_has_pending_settlement
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability import runtime_events
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.streaming.artifact_draft_projection import (
    artifact_control_parts_changed,
    load_artifact_privacy_context,
    withhold_drafts_from_parts,
)
from agentflow_core.streaming.response import SSE_RESPONSE, create_sse_response
from agentflow_core.utils.async_tasks import bounded_gather
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import exact_str_or_none

logger = get_logger()

_T = TypeVar("_T")
CONVERSATION_STREAM_DEFAULT_POLL_INTERVAL_SECONDS = 0.5
CONVERSATION_STREAM_RUN_LIMIT = 100


router = APIRouter()


async def _ready_result(value: _T) -> _T:
    return value


def _unwrap_gathered_result(value: _T | BaseException) -> _T:
    if isinstance(value, BaseException):
        raise value
    return value


async def _list_conversation_stream_runs(
    conversation_id: str,
) -> tuple[list[ConversationRunData], list[ConversationRunData]]:
    """Return recent runs for display plus every currently active run."""
    recent_runs, active_status_runs = await asyncio.gather(
        ConversationService.list_runs(conversation_id, limit=CONVERSATION_STREAM_RUN_LIMIT),
        ConversationService.list_runs(
            conversation_id,
            statuses=tuple(CONVERSATION_RUN_OPEN_STATUSES),
            # This batched query replaces one query per open status; keep the same effective cap.
            limit=CONVERSATION_STREAM_RUN_LIMIT * len(CONVERSATION_RUN_OPEN_STATUSES),
        ),
    )
    stale_runs = [run for run in active_status_runs if is_stale_conversation_run(run)]
    if stale_runs:
        stale_results = await bounded_gather(
            *(_mark_conversation_run_stale(run) for run in stale_runs),
            return_exceptions=True,
        )
        for run, result in zip(stale_runs, stale_results, strict=True):
            if isinstance(result, Exception):
                runtime_events.log_conversation_stale_run_mark_failed(logger, conversation_id, run.id, str(result))
        recent_runs, active_status_runs = await asyncio.gather(
            ConversationService.list_runs(conversation_id, limit=CONVERSATION_STREAM_RUN_LIMIT),
            ConversationService.list_runs(
                conversation_id,
                statuses=tuple(CONVERSATION_RUN_OPEN_STATUSES),
                limit=CONVERSATION_STREAM_RUN_LIMIT * len(CONVERSATION_RUN_OPEN_STATUSES),
            ),
        )
    all_runs_by_id = {run.id: run for run in (*recent_runs, *active_status_runs)}
    recovered_pending = await recover_stale_settlements(all_runs_by_id.values())
    if recovered_pending:
        recent_runs, active_status_runs = await asyncio.gather(
            ConversationService.list_runs(conversation_id, limit=CONVERSATION_STREAM_RUN_LIMIT),
            ConversationService.list_runs(
                conversation_id,
                statuses=tuple(CONVERSATION_RUN_OPEN_STATUSES),
                limit=CONVERSATION_STREAM_RUN_LIMIT * len(CONVERSATION_RUN_OPEN_STATUSES),
            ),
        )
    active_runs: list[ConversationRunData] = []
    active_ids: set[str] = set()
    for run in active_status_runs:
        if run.id not in active_ids:
            active_ids.add(run.id)
            active_runs.append(run)

    displayed_ids = {run.id for run in recent_runs}
    return recent_runs + [run for run in active_runs if run.id not in displayed_ids], active_runs


async def _mark_conversation_run_stale(run: ConversationRunData) -> None:
    await ConversationService.reap_orphaned_run(run)


async def _build_conversation_stream_change_state(conversation_id: str, user_id: str) -> dict[str, Any]:
    """Build the lightweight state used to decide whether a full stream snapshot changed."""
    conversation = await ConversationService.get_conversation(conversation_id)
    if not conversation:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found")

    db = await get_database()
    parts_stats, run_result, markers = await asyncio.gather(
        ConversationStreamStore(db).get_conversation_parts_stats(conversation_id),
        _list_conversation_stream_runs(conversation_id),
        ConversationService.list_markers(
            conversation_id,
            user_id=user_id,
            state="active",
            limit=None,
        ),
    )
    budget_warnings = await list_budget_warnings_for_viewer(conversation_id, user_id)
    runs, active_runs = run_result
    active_run_ids = [run.id for run in active_runs]
    pending_execution_count = parts_stats.get("pending_execution_count") or 0
    is_active = (
        bool(active_runs)
        or bool(pending_execution_count)
        or bool(parts_stats["pending_collaboration"])
        or any(run_has_pending_settlement(run) for run in runs)
        or (not runs and bool(parts_stats.get("streaming_text_count")))
    )

    return {
        "is_active": is_active,
        "_conversation": conversation,
        "_run_result": run_result,
        "_markers": markers,
        "cursor": {
            "max_seq": parts_stats.get("max_seq") or 0,
            "part_count": parts_stats.get("total") or 0,
            "parts_latest_time": _to_iso(parts_stats.get("latest_time")),
            "run_count": len(runs),
            "marker_count": len(markers),
            "conversation_updated_at": _to_iso(conversation.updated_at),
            "run_statuses": {run.id: run.status for run in runs},
            "run_signatures": [
                stream_projection.run_change_signature(conversation_run_to_response(run).model_dump()) for run in runs
            ],
            "active_run_ids": active_run_ids,
            "streaming_text_count": parts_stats.get("streaming_text_count") or 0,
            "streaming_text_signature": parts_stats.get("streaming_text_signature"),
            "pending_execution_count": pending_execution_count,
            "pending_execution_signature": parts_stats.get("pending_execution_signature"),
            "pending_collaboration": bool(parts_stats["pending_collaboration"]),
            "marker_signatures": [_conversation_marker_to_response(marker).model_dump() for marker in markers],
            "conversation_replay_version": int(getattr(conversation, "replay_version", 0) or 0),
            "budget_warning_signatures": budget_warnings,
        },
    }


async def _build_conversation_stream_snapshot(
    conversation_id: str,
    user_id: str,
    *,
    conversation: ConversationData | None = None,
    budget_warnings: dict[str, BudgetWarningPayload] | None = None,
    run_result: tuple[list[ConversationRunData], list[ConversationRunData]] | None = None,
    markers: list[ConversationMarkerData] | None = None,
    pending_collaboration: bool | None = None,
    recovery_source: ConversationRecoverySource | None = None,
    previous_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a durable, UI-ready snapshot for stream resume/reconnect clients."""
    if conversation is None:
        conversation = await ConversationService.get_conversation(conversation_id)
    if not conversation:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found")

    db = await get_database()
    preceding_source = recovery_source
    recovery_source = await get_conversation_recovery_source(db, conversation_id, preceding_source)
    reusable_artifact_controls = _reusable_artifact_controls(
        previous_snapshot=previous_snapshot,
        preceding_source=preceding_source,
        user_id=user_id,
        recovery_source=recovery_source,
    )
    if pending_collaboration is None:
        pending_collaboration = await ConversationStreamStore(db).has_pending_root_wake(conversation_id)
    run_result_source: Awaitable[tuple[list[ConversationRunData], list[ConversationRunData]]]
    if run_result is None:
        run_result_source = _list_conversation_stream_runs(conversation_id)
    else:
        run_result_source = _ready_result(run_result)
    marker_source = (
        ConversationService.list_markers(
            conversation_id,
            user_id=user_id,
            state="active",
            limit=None,
        )
        if markers is None
        else _ready_result(markers)
    )

    (
        (metrics_result, attachments_result, parts_result, run_result_value, markers_result, timeline_runs_result),
        (budget_warnings_result, draft_ids_result),
    ) = await asyncio.gather(
        asyncio.gather(
            _ready_result(sorted(recovery_source.metrics.values(), key=lambda metric: (metric.timestamp, metric.id))),
            AttachmentStore(db).get_conversation_attachments(conversation_id),
            _ready_result(recovery_source.hydrated_parts),
            run_result_source,
            marker_source,
            _ready_result(sorted(recovery_source.runs.values(), key=lambda run: run.updated_at, reverse=True)),
            return_exceptions=True,
        ),
        asyncio.gather(
            list_budget_warnings_for_viewer(conversation_id, user_id)
            if budget_warnings is None
            else _ready_result(budget_warnings),
            _ready_result(reusable_artifact_controls["privacy"])
            if reusable_artifact_controls is not None
            else load_artifact_privacy_context(conversation_id),
            return_exceptions=True,
        ),
    )
    metrics = _unwrap_gathered_result(metrics_result)
    attachments = _unwrap_gathered_result(attachments_result)
    artifact_privacy = _unwrap_gathered_result(draft_ids_result)
    raw_parts = _unwrap_gathered_result(parts_result)
    run_result = _unwrap_gathered_result(run_result_value)
    markers = _unwrap_gathered_result(markers_result)
    budget_warnings = _unwrap_gathered_result(budget_warnings_result)
    timeline_runs = _unwrap_gathered_result(timeline_runs_result)
    approvals = (
        reusable_artifact_controls["approvals"]
        if reusable_artifact_controls is not None
        else await _timeline_approval_states(conversation_id, raw_parts)
    )
    controls = {
        "viewer": user_id,
        "conversation_metadata": conversation.metadata,
        "privacy": artifact_privacy,
        "attachments": attachments,
        "runs": [
            stream_projection.run_change_signature(conversation_run_to_response(run).model_dump())
            for run in timeline_runs
        ],
        "approvals": approvals,
        "warnings": budget_warnings,
    }
    selected_parts = incremental_tail_parts(recovery_source, previous_snapshot, controls)
    incremental = selected_parts is not None
    if selected_parts is None:
        selected_parts = raw_parts
    projected = withhold_drafts_from_parts(selected_parts, artifact_privacy)
    projected = await expand_visible_citation_parts(projected, surface="conversation_stream")
    selected_ids = {part.id for part in projected}
    selected_calls = {part.call_id for part in projected}
    messages = _build_timeline_from_parts(
        parts=projected,
        metrics=[metric for metric in metrics if metric.call_id in selected_calls] if incremental else metrics,
        attachments=[attachment for attachment in attachments if attachment.part_id in selected_ids]
        if incremental
        else attachments,
        conversation_metadata=conversation.metadata,
        conversation_origin_type=conversation.origin_type,
        conversation_origin_metadata=conversation.origin_metadata,
        runs=timeline_runs,
        memory_recall_viewer_user_id=user_id,
        budget_warnings_by_part_id=budget_warnings,
        approval_states=approvals,
    )
    projected_by_id = {part.id: part for part in projected}
    part_payloads = [stream_projection.part_payload(part) for part in projected]
    if incremental:
        assert previous_snapshot is not None
        scope_seq = previous_snapshot["_tail_scope"][1]
        prefix_parts = previous_snapshot["_parts"]
        prefix_end = bisect_left(prefix_parts, scope_seq, key=lambda part: part["seq"])
        part_payloads = prefix_parts[:prefix_end] + part_payloads
        messages = [message for message in previous_snapshot["messages"] if message["seq"] < scope_seq] + messages
        projected_by_id = {
            key: part for key, part in previous_snapshot["_projection_parts"].items() if part.seq < scope_seq
        } | projected_by_id
    parts = [projected_by_id[part.id] for part in raw_parts]
    result = _stream_snapshot_payload(
        markers=markers,
        run_result=run_result,
        parts=parts,
        pending_collaboration=pending_collaboration,
        conversation=conversation,
        messages=messages,
        controls=controls,
        projected_by_id=projected_by_id,
        raw_parts=raw_parts,
        recovery_source=recovery_source,
        part_payloads=part_payloads,
        budget_warnings=budget_warnings,
    )

    if incremental:
        assert previous_snapshot is not None
        result["_delta_base_id"] = id(previous_snapshot)
        scope_seq = previous_snapshot["_tail_scope"][1]

        def tail_view(value: dict[str, Any]) -> dict[str, Any]:
            return {
                **value,
                "messages": [message for message in value["messages"] if message["seq"] >= scope_seq],
                "_parts": [part for part in value["_parts"] if part["seq"] >= scope_seq],
            }

        result["_delta"] = stream_projection.stream_delta(tail_view(previous_snapshot), tail_view(result))

    return result


def _stream_snapshot_payload(
    *,
    markers: list[ConversationMarkerData],
    run_result: tuple[list[ConversationRunData], list[ConversationRunData]],
    parts,
    pending_collaboration: bool | None,
    conversation: ConversationData,
    messages,
    controls,
    projected_by_id,
    raw_parts,
    recovery_source: ConversationRecoverySource,
    part_payloads,
    budget_warnings: dict[str, BudgetWarningPayload] | None,
) -> dict[str, Any]:
    attention_status = _attention_status_from_active_markers(markers)
    runs, active_runs = run_result

    streaming_parts = [part for part in parts if stream_projection.is_streaming_text_part(part)]
    pending_execution_parts = [part for part in parts if stream_projection.is_pending_execution_part(part)]
    # Historical conversations may have a durable streaming assistant row but no
    # conversation_runs row. Prefer runs when they exist so a stale streaming part
    # from a terminal run does not hold the reconnect stream open forever.
    is_active = (
        bool(active_runs)
        or bool(pending_execution_parts)
        or pending_collaboration
        or any(run_has_pending_settlement(run) for run in runs)
        or (not runs and bool(streaming_parts))
    )
    max_seq = max((part.seq for part in parts), default=0)
    parts_latest_time = max((part.started_at for part in parts if part.started_at), default=None)

    run_payloads = [conversation_run_to_response(run).model_dump() for run in runs]
    marker_payloads = [_conversation_marker_to_response(marker).model_dump() for marker in markers]
    active_run_ids = [run.id for run in active_runs]
    streaming_part_ids = [part.id for part in streaming_parts]
    pending_execution_part_ids = [part.id for part in pending_execution_parts]
    conversation_payload = _conversation_metadata_payload(conversation)
    conversation_payload["has_active_generation"] = any(
        run.status in CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES for run in runs
    )
    conversation_payload["attention_status"] = attention_status

    result = {
        "conversation": conversation_payload,
        "messages": messages,
        "_projection_controls": controls,
        "_projection_parts": projected_by_id,
        "_tail_scope": tail_scope(raw_parts),
        "_recovery_source": recovery_source,
        "_parts": part_payloads,
        "runs": run_payloads,
        "markers": marker_payloads,
        "is_active": is_active,
        "active_run_ids": active_run_ids,
        "cursor": {
            "max_seq": max_seq,
            "part_count": len(parts),
            "parts_latest_time": _to_iso(parts_latest_time),
            "run_count": len(runs),
            "marker_count": len(markers),
            "conversation_updated_at": _to_iso(conversation.updated_at),
            "run_statuses": {run.id: run.status for run in runs},
            "run_signatures": [
                stream_projection.run_change_signature(conversation_run_to_response(run).model_dump()) for run in runs
            ],
            "active_run_ids": active_run_ids,
            "streaming_part_ids": streaming_part_ids,
            "streaming_text_count": len(streaming_parts),
            "streaming_text_signature": stream_projection.streaming_text_signature(streaming_parts),
            "pending_execution_part_ids": pending_execution_part_ids,
            "pending_execution_count": len(pending_execution_parts),
            "pending_execution_signature": pending_execution_signature(pending_execution_parts),
            "pending_collaboration": pending_collaboration,
            "marker_signatures": marker_payloads,
            "conversation_replay_version": int(getattr(conversation, "replay_version", 0) or 0),
            "budget_warning_signatures": budget_warnings,
        },
    }
    return result


def _reusable_artifact_controls(
    *,
    previous_snapshot: dict[str, Any] | None,
    preceding_source,
    user_id: str,
    recovery_source: ConversationRecoverySource,
):
    preceding_controls = (
        previous_snapshot.get("_projection_controls")
        if (
            previous_snapshot is not None
            and previous_snapshot.get("_recovery_source") is preceding_source
            and preceding_source is not None
        )
        else None
    )
    reusable_artifact_controls = (
        preceding_controls
        if (
            preceding_controls is not None
            and preceding_source is not None
            and preceding_controls["viewer"] == user_id
            and not recovery_source.changed_artifact_ids
            and not artifact_control_parts_changed(
                recovery_source.parts, preceding_source.parts, recovery_source.changed_part_ids
            )
        )
        else None
    )
    return reusable_artifact_controls


def _validate_conversation_stream_resume_cursor(cursor: str, *, conversation_id: str) -> int:
    seq = stream_projection.cursor_seq(cursor, conversation_id=conversation_id)
    if seq is None:
        raise ApiError(400, ErrorCode.CONVERSATION_STREAM_CURSOR_INVALID, "Invalid conversation stream cursor")
    return seq


async def _wait_for_conversation_stream_change(
    wake_cursor: ConversationStreamWakeCursor,
    *,
    poll_interval: float,
) -> None:
    if poll_interval <= 0:
        await asyncio.sleep(0)
        return
    try:
        await wait_for_conversation_stream_change(wake_cursor, timeout_seconds=poll_interval)
    except asyncio.TimeoutError:
        return


async def open_conversation_stream(
    conversation_id: str,
    user_id: str,
    *,
    tenant_id: str | None,
    poll_interval: float,
    watch_goal: bool,
    resume_cursor: str | None,
    resume_seq: int | None,
) -> AsyncGenerator[JsonObject, None]:
    """Build the viewer's first durable snapshot, then return the stream of snapshots that starts from it.

    The snapshot is built before the generator is returned, so a missing conversation fails the request
    instead of the open SSE stream.
    """
    initial_snapshot = await _build_conversation_stream_snapshot(conversation_id, user_id)
    return _conversation_stream_events(
        conversation_id,
        user_id,
        tenant_id=tenant_id,
        poll_interval=poll_interval,
        watch_goal=watch_goal,
        initial_snapshot=initial_snapshot,
        resume_cursor=resume_cursor,
        resume_seq=resume_seq,
    )


async def _conversation_stream_events(
    conversation_id: str,
    user_id: str,
    *,
    tenant_id: str | None = None,
    poll_interval: float,
    watch_goal: bool = False,
    initial_snapshot: dict[str, Any] | None = None,
    resume_cursor: str | None = None,
    resume_seq: int | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Yield initial and changed durable conversation snapshots until idle.

    Resume cursors do not trigger partial event replay. This stream is a
    durable snapshot recovery contract: reconnecting clients send either the
    browser's ``Last-Event-ID`` or a ``cursor`` query value, and the first event
    is still the current full snapshot so clients can replace local state.
    """
    last_snapshot_signature: str | None = None
    last_change_state_signature: str | None = None
    last_change_token: ConversationChangeToken | None = None
    last_emitted_snapshot: dict[str, Any] | None = None
    snapshot = initial_snapshot
    if resume_cursor is not None:
        cursor_seq = _validate_conversation_stream_resume_cursor(resume_cursor, conversation_id=conversation_id)
        if resume_seq is None:
            resume_seq = cursor_seq
        elif resume_seq != cursor_seq:
            raise ApiError(
                400, ErrorCode.CONVERSATION_STREAM_CURSOR_INVALID, "Conversation stream cursor sequence mismatch"
            )

    attached_subscribers, failed_attach_root_call_ids = await _attach_run_subscribers(conversation_id)

    try:
        db = None
        while True:
            # Re-anchor presence each iteration so a watch that outlives the
            # hard-ceiling TTL is not evicted mid-stream and its run wrongly
            # exposed to idle-cancel. Best-effort: a refresh blip must not break
            # the recovery stream.
            for root_call_id, subscriber_token in attached_subscribers:
                try:
                    await detached_run_subscriber_refresh(root_call_id, subscriber_token)
                except Exception as exc:  # noqa: BLE001 - presence refresh is best-effort.
                    runtime_events.log_subscriber_refresh_error(logger, root_call_id, type(exc).__name__, exc_info=True)
            wake_cursor = await capture_conversation_stream_wake_cursor(conversation_id, tenant_id=tenant_id)
            if snapshot is None:
                if db is None:
                    db = await get_database()
                previous_source = (
                    last_emitted_snapshot.get("_recovery_source") if last_emitted_snapshot is not None else None
                )
                change_token = await ConversationStreamStore(db).get_conversation_stream_change_token(
                    conversation_id, recovery_snapshot=previous_source.snapshot if previous_source is not None else None
                )
                if change_token is None:
                    raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found")
                title_wait_expired = (
                    last_emitted_snapshot is not None
                    and not last_emitted_snapshot["is_active"]
                    and 0 < stream_projection.pending_title_until(last_emitted_snapshot) <= time.time()
                )
                if (
                    change_token == last_change_token
                    and not change_token.get("recovery_changed", False)
                    and not title_wait_expired
                ):
                    await _wait_for_conversation_stream_change(wake_cursor, poll_interval=poll_interval)
                    continue
                if not await verify_conversation_access(conversation_id, user_id):
                    # A revoked viewer's open connection must close before reading the next update.
                    return
                if previous_source is not None and (
                    last_change_token is not None or change_token.get("recovery_changed", False)
                ):
                    # An established source refresh computes the exact cursor for
                    # indexed and parent-only changes alike. A preliminary parts
                    # statistics query would scan the same history redundantly.
                    # Reap/reconcile lifecycle state before capturing its source snapshot.
                    run_result = await _list_conversation_stream_runs(conversation_id)
                    snapshot = await _build_conversation_stream_snapshot(
                        conversation_id,
                        user_id,
                        run_result=run_result,
                        recovery_source=previous_source,
                        previous_snapshot=last_emitted_snapshot,
                    )
                    change_state_signature = stream_projection.change_signature(
                        stream_projection.change_state_from_snapshot(snapshot)
                    )
                else:
                    change_state = await _build_conversation_stream_change_state(conversation_id, user_id)
                    change_state_signature = stream_projection.change_signature(change_state)
                    if change_state_signature == last_change_state_signature and not title_wait_expired:
                        last_change_token = change_token
                        await _wait_for_conversation_stream_change(wake_cursor, poll_interval=poll_interval)
                        continue
                    snapshot = await _build_conversation_stream_snapshot(
                        conversation_id,
                        user_id,
                        conversation=change_state["_conversation"],
                        budget_warnings=change_state["cursor"]["budget_warning_signatures"],
                        run_result=change_state.get("_run_result"),
                        markers=change_state.get("_markers"),
                        pending_collaboration=change_state["cursor"]["pending_collaboration"],
                        recovery_source=previous_source,
                        previous_snapshot=last_emitted_snapshot,
                    )
                last_change_token = {**change_token, "recovery_changed": False}
            else:
                change_state = stream_projection.change_state_from_snapshot(snapshot)
                change_state_signature = stream_projection.change_signature(change_state)

            snapshot_signature, last_snapshot_signature = _snapshot_signatures(
                last_emitted_snapshot, snapshot, last_snapshot_signature
            )
            if snapshot_signature != last_snapshot_signature:
                event = stream_projection.snapshot_or_update_event(
                    "conversation_snapshot" if last_snapshot_signature is None else "conversation_update",
                    conversation_id,
                    snapshot,
                    previous_snapshot=last_emitted_snapshot,
                )
                if last_snapshot_signature is None:
                    _add_recovery_details(
                        resume_cursor=resume_cursor,
                        resume_seq=resume_seq,
                        attached_subscribers=attached_subscribers,
                        failed_attach_root_call_ids=failed_attach_root_call_ids,
                        event=event,
                    )
                yield event
                last_snapshot_signature = snapshot_signature
                last_emitted_snapshot = snapshot
            if last_emitted_snapshot is not None:
                last_emitted_snapshot.update({key: value for key, value in snapshot.items() if key.startswith("_")})
            last_change_state_signature = change_state_signature

            if not snapshot["is_active"] and stream_projection.pending_title_until(snapshot) <= time.time():
                if watch_goal and stream_projection.has_open_goal(snapshot):
                    await _wait_for_conversation_stream_change(wake_cursor, poll_interval=poll_interval)
                    snapshot = None
                    continue

                max_seq = snapshot["cursor"]["max_seq"]
                # Suffix the complete-sentinel id so a reconnecting client's
                # `Last-Event-ID` can disambiguate it from the
                # snapshot/update event that fires immediately before it on
                # the same `max_seq`.
                yield conversation_stream_complete_event(
                    conversation_id=conversation_id,
                    event_id=stream_projection.sse_id(conversation_id, snapshot["cursor"]) + ":complete",
                    cursor=snapshot["cursor"],
                    seq=max_seq,
                )
                return

            await _wait_for_conversation_stream_change(wake_cursor, poll_interval=poll_interval)
            snapshot = None
    finally:
        for root_call_id, subscriber_token in attached_subscribers:
            try:
                await detached_run_subscriber_detached(root_call_id, subscriber_token)
            except Exception as exc:  # noqa: BLE001 - cleanup must continue for sibling root calls.
                runtime_events.log_subscriber_detach_failed(logger, root_call_id, redact_text(str(exc)), exc_info=True)


async def _attach_run_subscribers(conversation_id: str) -> tuple[list[tuple[str, str]], list[str]]:
    # This stream is the reconnect path for a detached run whose originating
    # SSE has closed. While it is connected it is a subscriber for that run,
    # so report presence to the run's idle watchdog: reconnecting within the
    # idle window keeps the run alive. Presence is recorded in the shared
    # cross-worker store, so this keeps the run alive even when it is consumed
    # on a different API worker. Lazy import — the module-level edge is
    # execution.py -> conversations.py. Attach to every in-flight run's
    # root_call_id; presence for a non-detached run id is a harmless no-op.

    seen_root_call_ids: set[str] = set()
    # Only ids we actually attached (token captured) are detached on close, so
    # an attach that raised never decrements another subscriber's presence.
    attached_subscribers: list[tuple[str, str]] = []
    failed_attach_root_call_ids: list[str] = []
    in_flight_runs = await ConversationService.list_runs(
        conversation_id,
        statuses=tuple(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
    )
    for run in in_flight_runs:
        root_call_id = exact_str_or_none(run.root_call_id)
        if root_call_id is None or root_call_id in seen_root_call_ids:
            continue
        seen_root_call_ids.add(root_call_id)
        try:
            subscriber_token = await detached_run_subscriber_attached(root_call_id)
        except Exception as exc:  # noqa: BLE001 - recovery should still stream the current snapshot.
            runtime_events.log_subscriber_attach_failed(logger, root_call_id, redact_text(str(exc)), exc_info=True)
            failed_attach_root_call_ids.append(root_call_id)
            continue
        attached_subscribers.append((root_call_id, subscriber_token))
    return attached_subscribers, failed_attach_root_call_ids


def _snapshot_signatures(
    last_emitted_snapshot: dict[str, Any] | None, snapshot, last_snapshot_signature: str | None
) -> tuple[str | None, str | None]:
    if last_emitted_snapshot is not None and snapshot.get("_delta_base_id") == id(last_emitted_snapshot):
        delta = snapshot["_delta"]

        def metadata(value: dict[str, Any]) -> dict[str, Any]:
            return {key: item for key, item in value.items() if not key.startswith("_") and key != "messages"}

        changed = any(
            delta[key] for key in ("messages", "changed_parts", "removed_message_ids", "removed_part_ids")
        ) or stream_projection.snapshot_signature(metadata(snapshot)) != stream_projection.snapshot_signature(
            metadata(last_emitted_snapshot)
        )
        snapshot_signature = f"incremental:{id(snapshot)}" if changed else last_snapshot_signature
    else:
        if (
            last_emitted_snapshot is not None
            and last_snapshot_signature
            and last_snapshot_signature.startswith("incremental:")
        ):
            last_snapshot_signature = stream_projection.snapshot_signature(last_emitted_snapshot)
        snapshot_signature = stream_projection.snapshot_signature(snapshot)
    return snapshot_signature, last_snapshot_signature


def _add_recovery_details(
    *,
    resume_cursor: str | None,
    resume_seq: int | None,
    attached_subscribers: list[tuple[str, str]],
    failed_attach_root_call_ids: list[str],
    event,
) -> None:
    recovery: dict[str, Any] = {}
    if resume_cursor:
        recovery.update(
            {
                "mode": CONVERSATION_STREAM_RECOVERY_MODE,
                "requested_cursor": resume_cursor,
                "last_seen_seq": resume_seq,
            }
        )
    if attached_subscribers or failed_attach_root_call_ids:
        recovery["detached_run_watchdog"] = {
            "mode": "redis_shared_best_effort",
            "attached_root_call_ids": [root_call_id for root_call_id, _token in attached_subscribers],
            "failed_root_call_ids": failed_attach_root_call_ids,
        }
    if recovery:
        event["recovery"] = recovery


async def _conversation_stream_wire_events(
    events: AsyncGenerator[dict[str, Any], None],
) -> AsyncGenerator[dict[str, Any], None]:
    """Validate the public envelope once at HTTP handoff; keep domain JSON flexible."""
    async with aclosing(events) as owned:
        async for event in owned:
            yield ConversationStreamEvent.model_validate(event).model_dump(exclude_unset=True)


@router.get("/{conversation_id}/changes/stream", response_class=StreamingResponse, responses=SSE_RESPONSE)
async def stream_conversation_changes(
    conversation_id: Annotated[str, Path(description="The conversation ID")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_conversation_principal)],
):
    """Observe durable invalidations while visible, including when the conversation is idle.

    Reconnect starts with the current revision. This observer does not attach
    execution presence or cancel a producer when its browser disconnects.
    """
    await require_conversation_access(conversation_id, current_user.user_id)
    sse_lease = await acquire_sse_slot_or_503(
        tenant_id=current_user.tenant_name,
        user_id=current_user.user_id,
    )
    try:
        # Capture the hint before reading durable state so a concurrent commit
        # cannot disappear between the initial read and subscribing.
        cursor = await capture_conversation_stream_wake_cursor(conversation_id, tenant_id=current_user.tenant_name)
        revision = await conversation_revision(conversation_id)
        return create_sse_response(
            conversation_change_events(
                conversation_id,
                current_user.user_id,
                tenant_id=current_user.tenant_name,
                cursor=cursor,
                revision=revision,
            ),
            cancel_on_disconnect=False,
            sse_lease=sse_lease,
        )
    except BaseException:
        sse_lease.release()
        raise


@router.get("/{conversation_id}/stream", response_class=StreamingResponse, responses=CONVERSATION_STREAM_RESPONSES)
async def stream_conversation_updates(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    poll_interval: Annotated[
        float,
        Query(
            ge=0.2,
            le=5.0,
            description="Seconds between durable timeline refresh checks while a run is active",
        ),
    ] = CONVERSATION_STREAM_DEFAULT_POLL_INTERVAL_SECONDS,
    cursor: Annotated[
        str | None,
        Query(
            description="Optional conversation stream cursor from a prior SSE event id",
        ),
    ] = None,
    last_event_id: Annotated[
        str | None,
        Header(alias="Last-Event-ID"),
    ] = None,
    watch_goal: Annotated[
        bool,
        Query(
            description="Keep the stream open while the conversation has an active goal, even when no run is active.",
        ),
    ] = False,
):
    """Stream durable conversation snapshots for refresh/reconnect recovery.

    The initial event always contains the current timeline, runs, and markers.
    If a run is still active, subsequent events are emitted whenever the
    persisted conversation state changes. Client disconnect only detaches this
    observer; it must not cancel the backing agent run.

    ``Last-Event-ID`` and ``cursor`` are accepted as reconnect hints. They do
    not request a partial replay; the recovery behavior is intentionally a full
    durable snapshot followed by changed snapshots while active.
    """
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )
    resume_cursor = cursor if cursor is not None else last_event_id
    resume_seq = (
        _validate_conversation_stream_resume_cursor(resume_cursor, conversation_id=conversation_id)
        if resume_cursor is not None
        else None
    )
    sse_lease = await acquire_sse_slot_or_503(
        tenant_id=current_user.tenant_name,
        user_id=current_user.user_id,
    )
    try:
        event_generator = await open_conversation_stream(
            conversation_id,
            current_user.user_id,
            tenant_id=current_user.tenant_name,
            poll_interval=poll_interval,
            watch_goal=watch_goal,
            resume_cursor=resume_cursor,
            resume_seq=resume_seq,
        )
        return create_sse_response(
            _conversation_stream_wire_events(event_generator),
            cancel_on_disconnect=False,
            sse_lease=sse_lease,
        )
    except BaseException:
        sse_lease.release()
        raise
