"""Stale async job recovery: requeue or settle background jobs whose processing lease expired.

The sweep runs in one transaction per bounded batch. Its phases run in a fixed order: lock the batch,
quarantine corrupt metadata, classify persisted item state, requeue replayable jobs, settle terminal jobs and
their execution parts, then commit and notify.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from typing import Any

import sqlalchemy as sa

from config.settings import ASYNC_STALE_RECOVERY_MAX_ATTEMPTS
from framework.batch.background_follow_up import (
    background_result_extra_metadata,
    background_result_output_data,
    build_background_completion_follow_up_payload,
    knowledge_base_scope_from_async_job_config,
)
from framework.batch.job_store import (
    _ASYNC_RECOVERY_OPERATIONS,
    _BACKGROUND_COMPLETION_ROLES_BY_OPERATION,
    STALE_ASYNC_RECOVERY_EXHAUSTED_ERROR,
    STALE_RECOVERY_BATCH_SIZE,
    _classify_stale_async_items,
    _recovered_background_result,
    _select_stale_async_jobs_in_session,
)
from framework.database.connection import get_current_tenant, get_database
from framework.logging.enhanced_logger import get_logger
from framework.services.background_follow_up_jobs import (
    BackgroundCompletion,
    persist_background_completion_receipt_in_session,
)
from framework.services.execution_contract import build_execution_part_id, is_execution_request_part_type
from framework.services.execution_service import ExecutionService
from framework.services.outbox_handler_names import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
from framework.services.outbox_service import enqueue_outbox_in_session, schedule_outbox_apply
from framework.services.response_write_fences import (
    _RECLAIMED_NESTED_REQUEST_ERROR,
    _RECLAIMED_NESTED_REQUEST_METADATA,
    load_reclaimed_sub_agent_nested_requests_in_session,
    load_recovered_job_settlements_in_session,
    reclaimed_sub_agent_nested_request_settlement_in_session,
    recovered_job_settlement_in_session,
)
from framework.streaming.conversation_stream_notifications import notify_conversation_stream_changed

logger = get_logger()

ChangedConversations = set[tuple[str | None, str]]
FollowUpOutboxRows = list[tuple[str, dict[str, Any]]]

_QUARANTINE_INVALID_METADATA_SQL = """
                        UPDATE batch_jobs SET status='failed', completed_at=:now,
                            error='Invalid batch job metadata', abandonment_reason='invalid_metadata',
                            claim_token=NULL, claim_started_at=NULL, claim_owner_id=NULL,
                            lease_expires_at=NULL, heartbeat_at=NULL, run_after=NULL
                        WHERE id=ANY(CAST(:job_ids AS VARCHAR(255)[]))
                            AND status='processing' AND lease_expires_at<:now
                    """

_ITEM_SUMMARY_SQL = """
                    SELECT job_id,
                           COUNT(*) AS item_count,
                           BOOL_AND(status = 'completed') AS all_completed,
                           BOOL_OR(status = 'failed') AS any_failed,
                           BOOL_OR(status = 'cancelled') AS any_cancelled,
                           MAX(processed_at) AS last_item_processed_at
                    FROM batch_job_items
                    WHERE job_id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                    GROUP BY job_id
                    """

_RESPONSE_ITEMS_SQL = """
                        SELECT job_id, status, result, error, processed_at
                        FROM batch_job_items
                        WHERE job_id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                        ORDER BY job_id, item_index
                        """

_REQUEUE_JOBS_SQL = """
                        UPDATE batch_jobs AS jobs
                        SET status = 'queued',
                            processed_items = 0,
                            failed_attempts = jobs.failed_attempts + 1,
                            started_at = NULL,
                            completed_at = NULL,
                            error = NULL,
                            claim_token = NULL,
                            claim_started_at = NULL,
                            lease_expires_at = NULL,
                            heartbeat_at = NULL,
                            abandonment_reason = 'lease_expired'
                        FROM unnest(
                            CAST(:job_ids AS VARCHAR(255)[]),
                            CAST(:started_ats AS TIMESTAMPTZ[])
                        ) AS candidates(id, started_at)
                        WHERE jobs.id = candidates.id
                          AND jobs.status = 'processing'
                          AND jobs.started_at = candidates.started_at
                          AND jobs.lease_expires_at < :now
                        RETURNING jobs.id, jobs.status, jobs.started_at, jobs.completed_at, jobs.claim_token,
                                  jobs.claim_started_at, jobs.lease_expires_at, jobs.heartbeat_at,
                                  jobs.abandonment_reason, jobs.metadata
                        """

_RESET_REQUEUED_ITEMS_SQL = """
                            UPDATE batch_job_items
                            SET status = 'pending',
                                result = NULL,
                                error = NULL,
                                processed_at = NULL
                            WHERE job_id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                            """

_LOCK_RECLAIMED_CONVERSATIONS_SQL = """
                                SELECT conversations.id
                                FROM conversations
                                WHERE conversations.id = ANY(CAST(:conversation_ids AS VARCHAR(255)[]))
                                   OR conversations.id IN (
                                       SELECT conversation_id
                                       FROM conversation_parts
                                       WHERE id = ANY(CAST(:part_ids AS VARCHAR(255)[]))
                                   )
                                ORDER BY conversations.id
                                FOR UPDATE
                                """

_REQUEUE_PARTS_SQL = """
                                UPDATE conversation_parts
                                SET status = 'queued'
                                WHERE id = ANY(CAST(:part_ids AS VARCHAR(255)[]))
                                """

_TERMINAL_JOBS_SQL = """
                        UPDATE batch_jobs AS jobs
                        SET status = recovered.status,
                            processed_items = CASE
                                WHEN recovered.abandonment_reason = 'stale_recovery_exhausted' THEN jobs.processed_items
                                ELSE recovered.processed_items END,
                            completed_at = :completed_at,
                            error = recovered.error,
                            claim_token = NULL,
                            claim_started_at = NULL,
                            lease_expires_at = NULL,
                            heartbeat_at = NULL,
                            abandonment_reason = recovered.abandonment_reason,
                            failed_attempts = jobs.failed_attempts + CASE
                                WHEN recovered.abandonment_reason = 'stale_recovery_exhausted' THEN 1 ELSE 0 END
                        FROM unnest(
                            CAST(:job_ids AS VARCHAR(255)[]),
                            CAST(:statuses AS VARCHAR(50)[]),
                            CAST(:processed_items AS INTEGER[]),
                            CAST(:errors AS TEXT[]),
                            CAST(:abandonment_reasons AS TEXT[])
                        ) AS recovered(id, status, processed_items, error, abandonment_reason)
                        WHERE jobs.id = recovered.id
                          AND jobs.status = 'processing'
                          AND jobs.lease_expires_at < :now
                        RETURNING jobs.id
                        """

_TERMINAL_REQUEST_ROWS_SQL = """
                        SELECT id, conversation_id, part_type, call_id, parent_call_id, root_call_id,
                               tool_name, started_at
                        FROM conversation_parts
                        WHERE id = ANY(CAST(:part_ids AS VARCHAR(255)[]))
                        """

_NON_REQUEST_COMPLETIONS_SQL = """
                        UPDATE conversation_parts AS parts
                        SET status = recovered.status,
                            completed_at = COALESCE(parts.completed_at, recovered.completed_at)
                        FROM unnest(
                            CAST(:part_ids AS VARCHAR(255)[]),
                            CAST(:statuses AS VARCHAR(50)[]),
                            CAST(:completed_ats AS TIMESTAMPTZ[])
                        ) AS recovered(id, status, completed_at)
                        WHERE parts.id = recovered.id
                        """


async def _persist_recovered_background_completion_receipt_in_session(
    session: Any, *, follow_up_payload: dict[str, Any], config: dict[str, Any], status: str
) -> None:
    """Persist the root-level completion receipt for a background job settled by stale recovery."""
    await persist_background_completion_receipt_in_session(
        session,
        completion=BackgroundCompletion.model_validate(follow_up_payload),
        config=config,
        status=status,
    )


@dataclass(frozen=True)
class _StaleAsyncRecoveryCandidate:
    """Parsed stale job plus its persisted item state for one recovery batch."""

    job_id: str
    total_items: int
    started_at: datetime
    metadata: dict[str, Any]
    config: dict[str, Any]
    item_count: int
    last_item_processed_at: datetime | None
    response_item_rows: list[Any]
    status: str | None
    error: str | None
    abandonment_reason: str = "lease_expired"

    def execution_call(self) -> tuple[str, str] | None:
        """Return ``(tool_call_id, request part id)`` for a job whose execution row lives in a conversation."""
        tool_call_id = self.config.get("tool_call_id")
        conversation_id = self.config.get("conversation_id")
        if not isinstance(tool_call_id, str) or not tool_call_id.strip():
            return None
        if not isinstance(conversation_id, str) or not conversation_id:
            return None
        return tool_call_id.strip(), build_execution_part_id(conversation_id, tool_call_id.strip())


def _owned_execution_part_ids(candidates: list[_StaleAsyncRecoveryCandidate], job_ids: set[str]) -> list[str]:
    """Sorted request part ids of background tool and sub-agent candidates among ``job_ids``."""
    return sorted(
        {
            execution_call[1]
            for candidate in candidates
            if candidate.job_id in job_ids
            and candidate.metadata.get("operation") in _BACKGROUND_COMPLETION_ROLES_BY_OPERATION
            and (execution_call := candidate.execution_call()) is not None
        }
    )


async def _quarantine_invalid_metadata_jobs(session: Any, stale_jobs: list[Any], now: datetime) -> int:
    """Fail locked expired jobs whose metadata is corrupt; return how many were quarantined."""
    invalid_ids = [str(row.id) for row in stale_jobs if row.invalid_metadata]
    if not invalid_ids:
        return 0
    # The selected rows are locked and expired. Quarantine only the
    # job outcome: item results, provider attempts and charges remain
    # immutable evidence, never guessed or replayed from corrupt data.
    await session.execute(
        sa.text(_QUARANTINE_INVALID_METADATA_SQL),
        {"job_ids": invalid_ids, "now": now},
    )
    logger.error(
        "Quarantined expired jobs with invalid metadata",
        event="batch_job.invalid_metadata",
        data={"job_ids": invalid_ids},
    )
    return len(invalid_ids)


def _parse_stale_job_metadata(
    stale_jobs: list[Any], tenant_id: str | None
) -> tuple[dict[str, tuple[dict[str, Any], dict[str, Any]]], list[str]]:
    """Parse recoverable jobs' metadata; return them by id plus the ids that own a tool call response."""
    parsed_jobs: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    response_job_ids: list[str] = []
    for row in stale_jobs:
        metadata = row.metadata
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except json.JSONDecodeError as e:
                logger.warning(
                    f"Skipping stale job with invalid metadata JSON (job_id={row.id}): {e}",
                    event="batch_job.stale_metadata_invalid",
                )
                continue
        if not isinstance(metadata, dict):
            continue

        operation = metadata.get("operation")
        metadata_tenant_id = metadata.get("tenant_id")
        raw_config = metadata.get("config")
        config: dict[str, Any] = raw_config if isinstance(raw_config, dict) else {}
        if operation not in _ASYNC_RECOVERY_OPERATIONS:
            continue
        if tenant_id is not None and metadata_tenant_id != tenant_id:
            continue

        job_id = str(row.id)
        parsed_jobs[job_id] = (metadata, config)
        tool_call_id = config.get("tool_call_id")
        if isinstance(tool_call_id, str) and tool_call_id.strip():
            response_job_ids.append(job_id)
    return parsed_jobs, response_job_ids


async def _load_response_item_rows(session: Any, response_job_ids: list[str]) -> dict[str, list[Any]]:
    """Load the ordered item rows of jobs whose result becomes a tool call response."""
    item_rows_by_job_id: dict[str, list[Any]] = {job_id: [] for job_id in response_job_ids}
    if response_job_ids:
        item_result = await session.execute(
            sa.text(_RESPONSE_ITEMS_SQL),
            {"job_ids": response_job_ids},
        )
        for item_row in item_result.fetchall():
            item_rows_by_job_id[str(item_row.job_id)].append(item_row)
    return item_rows_by_job_id


def _recovery_candidate(
    row: Any,
    *,
    metadata: dict[str, Any],
    config: dict[str, Any],
    summary: Any,
    response_item_rows: list[Any],
) -> _StaleAsyncRecoveryCandidate:
    """Classify one stale job from its persisted item summary and replay attempts."""
    item_count = int(summary.item_count) if summary is not None else 0
    status, error = _classify_stale_async_items(
        item_count=item_count,
        all_completed=summary.all_completed if summary is not None else None,
        any_failed=summary.any_failed if summary is not None else None,
        any_cancelled=summary.any_cancelled if summary is not None else None,
    )
    exhausted = status is None and row.failed_attempts + 1 >= ASYNC_STALE_RECOVERY_MAX_ATTEMPTS
    if exhausted:
        status = "failed"
        error = STALE_ASYNC_RECOVERY_EXHAUSTED_ERROR
    return _StaleAsyncRecoveryCandidate(
        job_id=str(row.id),
        total_items=int(row.total_items or 0),
        started_at=row.started_at,
        metadata=metadata,
        config=config,
        item_count=item_count,
        last_item_processed_at=(summary.last_item_processed_at if summary is not None else None),
        response_item_rows=response_item_rows,
        status=status,
        error=error,
        abandonment_reason="stale_recovery_exhausted" if exhausted else "lease_expired",
    )


async def _load_recovery_candidates(
    session: Any, stale_jobs: list[Any], tenant_id: str | None
) -> list[_StaleAsyncRecoveryCandidate]:
    """Summarize each valid stale job's items and classify it as requeue or terminal."""
    stale_job_ids = [str(row.id) for row in stale_jobs]
    summary_result = await session.execute(
        sa.text(_ITEM_SUMMARY_SQL),
        {"job_ids": stale_job_ids},
    )
    item_summaries = {str(summary.job_id): summary for summary in summary_result.fetchall()}
    parsed_jobs, response_job_ids = _parse_stale_job_metadata(stale_jobs, tenant_id)
    item_rows_by_job_id = await _load_response_item_rows(session, response_job_ids)

    candidates: list[_StaleAsyncRecoveryCandidate] = []
    for row in stale_jobs:
        job_id = str(row.id)
        parsed_job = parsed_jobs.get(job_id)
        if parsed_job is None:
            continue
        metadata, config = parsed_job
        candidates.append(
            _recovery_candidate(
                row,
                metadata=metadata,
                config=config,
                summary=item_summaries.get(job_id),
                response_item_rows=item_rows_by_job_id.get(job_id, []),
            )
        )
    return candidates


async def _requeue_job_rows(
    session: Any, requeue_candidates: list[_StaleAsyncRecoveryCandidate], now: datetime
) -> list[Any]:
    """Requeue candidates whose processing attempt is unchanged; log the ones a live worker still owns."""
    requeue_result = await session.execute(
        sa.text(_REQUEUE_JOBS_SQL),
        {
            "job_ids": [candidate.job_id for candidate in requeue_candidates],
            "started_ats": [candidate.started_at for candidate in requeue_candidates],
            "now": now,
        },
    )
    requeued_job_rows = requeue_result.mappings().all()
    requeued_job_ids = {str(requeued_row["id"]) for requeued_row in requeued_job_rows}
    skipped_requeue_ids = {candidate.job_id for candidate in requeue_candidates} - requeued_job_ids
    for skipped_job_id in sorted(skipped_requeue_ids):
        logger.info(f"Skipping stale job {skipped_job_id} — started_at changed (worker still alive?)")
    return requeued_job_rows


async def _lock_reclaimed_conversations(
    session: Any,
    requeue_candidates: list[_StaleAsyncRecoveryCandidate],
    reclaimed_sub_agent_ids: set[str],
    requeued_part_ids: list[str],
) -> None:
    """Lock reclaimed sub-agents' conversations in canonical completion order before touching their requests."""
    # Match canonical completion's conversation-before-request lock order. Include
    # metadata conversations even when the owner request row is already missing.
    reclaimed_conversation_ids = sorted(
        {
            candidate.config["conversation_id"]
            for candidate in requeue_candidates
            if candidate.job_id in reclaimed_sub_agent_ids
            and isinstance(candidate.config.get("conversation_id"), str)
            and candidate.config["conversation_id"]
            and candidate.config["conversation_id"] == candidate.config["conversation_id"].strip()
        }
    )
    await session.execute(
        sa.text(_LOCK_RECLAIMED_CONVERSATIONS_SQL),
        {"conversation_ids": reclaimed_conversation_ids, "part_ids": requeued_part_ids},
    )


async def _fail_reclaimed_nested_requests(
    session: Any,
    reclaimed_sub_agent_rows: list[Any],
    now: datetime,
    changed_conversations: ChangedConversations,
) -> None:
    """Fail the nested execution requests a reclaimed sub-agent left open in its conversation."""
    nested_request_sources = await load_reclaimed_sub_agent_nested_requests_in_session(
        session, reclaimed_sub_agent_rows, completed_at=now
    )
    for source in nested_request_sources:
        async with reclaimed_sub_agent_nested_request_settlement_in_session(session, source) as completed_at:
            completed_part = await ExecutionService.complete_execution_part(
                part_id=source.request_id,
                output_data=None,
                error_info=_RECLAIMED_NESTED_REQUEST_ERROR,
                status="failed",
                extra_metadata=_RECLAIMED_NESTED_REQUEST_METADATA,
                completed_at=completed_at,
                session=session,
            )
        if completed_part is None:
            raise ValueError(f"Reclaimed nested execution part not found: {source.request_id}")
        changed_conversations.add((source.tenant_name, source.conversation_id))


async def _requeue_stale_jobs(
    session: Any,
    requeue_candidates: list[_StaleAsyncRecoveryCandidate],
    now: datetime,
    changed_conversations: ChangedConversations,
) -> int:
    """Requeue replayable jobs, reset their items and execution parts; return how many were requeued."""
    requeued_job_rows = await _requeue_job_rows(session, requeue_candidates, now)
    requeued_job_ids = {str(requeued_row["id"]) for requeued_row in requeued_job_rows}
    if not requeued_job_ids:
        return 0
    await session.execute(
        sa.text(_RESET_REQUEUED_ITEMS_SQL),
        {"job_ids": sorted(requeued_job_ids)},
    )
    reclaimed_sub_agent_ids = {
        candidate.job_id
        for candidate in requeue_candidates
        if candidate.job_id in requeued_job_ids and candidate.metadata.get("operation") == "sub_agent_async"
    }
    requeued_part_ids = _owned_execution_part_ids(requeue_candidates, requeued_job_ids)
    if reclaimed_sub_agent_ids:
        await _lock_reclaimed_conversations(session, requeue_candidates, reclaimed_sub_agent_ids, requeued_part_ids)
    if requeued_part_ids:
        await session.execute(
            sa.text(_REQUEUE_PARTS_SQL),
            {"part_ids": requeued_part_ids},
        )

    reclaimed_sub_agent_rows = [row for row in requeued_job_rows if str(row["id"]) in reclaimed_sub_agent_ids]
    if reclaimed_sub_agent_rows:
        await _fail_reclaimed_nested_requests(session, reclaimed_sub_agent_rows, now, changed_conversations)
    return len(requeued_job_ids)


async def _mark_terminal_jobs(
    session: Any, terminal_candidates: list[_StaleAsyncRecoveryCandidate], now: datetime
) -> set[str]:
    """Settle terminal candidates whose lease is still expired; return the ids this sweep settled."""
    terminal_result = await session.execute(
        sa.text(_TERMINAL_JOBS_SQL),
        {
            "job_ids": [candidate.job_id for candidate in terminal_candidates],
            "statuses": [candidate.status for candidate in terminal_candidates],
            "processed_items": [
                candidate.item_count
                if candidate.abandonment_reason == "stale_recovery_exhausted"
                else candidate.total_items or candidate.item_count
                for candidate in terminal_candidates
            ],
            "errors": [candidate.error for candidate in terminal_candidates],
            "abandonment_reasons": [candidate.abandonment_reason for candidate in terminal_candidates],
            "completed_at": now,
            "now": now,
        },
    )
    terminal_job_ids = {str(terminal_row.id) for terminal_row in terminal_result.fetchall()}
    skipped_terminal_ids = {candidate.job_id for candidate in terminal_candidates} - terminal_job_ids
    for skipped_job_id in sorted(skipped_terminal_ids):
        logger.info(f"Skipping stale job {skipped_job_id} — processing lease changed (worker still alive?)")
    return terminal_job_ids


async def _load_terminal_request_rows(session: Any, terminal_part_ids: list[str]) -> dict[str, Any]:
    """Load the conversation request rows the settled terminal jobs own, by part id."""
    if not terminal_part_ids:
        return {}
    request_result = await session.execute(
        sa.text(_TERMINAL_REQUEST_ROWS_SQL),
        {"part_ids": terminal_part_ids},
    )
    return {str(request_row.id): request_row for request_row in request_result.fetchall()}


def _require_request_conversation_id(request_row: Any) -> str:
    """Validate a recovered job's request row and return its exact conversation id."""
    if not is_execution_request_part_type(request_row.part_type):
        raise ValueError("Recovered async job target is not an execution request")
    request_conversation_id = request_row.conversation_id
    if (
        not isinstance(request_conversation_id, str)
        or not request_conversation_id
        or request_conversation_id != request_conversation_id.strip()
    ):
        raise ValueError("Recovered async job request row is missing a valid conversation_id")
    return request_conversation_id


async def _enqueue_recovered_follow_up(
    session: Any,
    candidate: _StaleAsyncRecoveryCandidate,
    *,
    role: str,
    status: str,
    request_row: Any,
    request_conversation_id: str,
    tool_call_id: str,
    background_result: Any,
    follow_up_outbox_rows: FollowUpOutboxRows,
) -> None:
    """Record the completion receipt and queue the parent's follow-up for a recovered background job."""
    display_name = candidate.config.get("display_name")
    trigger_display = (
        f"{display_name} completed"
        if isinstance(display_name, str) and display_name
        else f"Background {role} completed"
    )
    follow_up_payload = build_background_completion_follow_up_payload(
        job_id=candidate.job_id,
        conversation_id=request_conversation_id,
        role=role,
        tool_name=request_row.tool_name,
        tool_call_id=tool_call_id,
        success=status == "completed",
        result=background_result,
        trigger_display=trigger_display,
        knowledge_base_scope=knowledge_base_scope_from_async_job_config(candidate.config),
    )
    if candidate.config["parent_call_id"] == candidate.config["root_call_id"]:
        await _persist_recovered_background_completion_receipt_in_session(
            session, follow_up_payload=follow_up_payload, config=candidate.config, status=status
        )
    outbox_id = await enqueue_outbox_in_session(
        session,
        HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP,
        follow_up_payload,
    )
    follow_up_outbox_rows.append((outbox_id, follow_up_payload))


async def _settle_recovered_request(
    session: Any,
    candidate: _StaleAsyncRecoveryCandidate,
    *,
    role: str,
    tool_call_id: str,
    part_id: str,
    request_row: Any,
    recovery_sources: dict[str, Any],
    now: datetime,
    tenant_id: str | None,
    changed_conversations: ChangedConversations,
    follow_up_outbox_rows: FollowUpOutboxRows,
) -> None:
    """Complete a terminal job's execution request part and queue its follow-up when it finished or failed."""
    request_conversation_id = _require_request_conversation_id(request_row)
    status = candidate.status
    if status is None:
        raise AssertionError("Terminal recovery candidate is missing a terminal status")
    background_result = _recovered_background_result(status, candidate.response_item_rows, candidate.error)
    output_data = background_result_output_data(background_result)
    error_info = None if status in {"completed", "cancelled"} else output_data
    recovery_extra_metadata = background_result_extra_metadata(background_result)
    completion_instant = candidate.last_item_processed_at
    if completion_instant is None:
        # No item recorded when it was processed, so when this
        # execution ended is genuinely unknown. Guessing would
        # put a confident wrong number on the row, so the sweep
        # time is used and the row says so: any reader of
        # ``duration_ms`` can see it is a recovery artifact
        # rather than a measurement.
        completion_instant = now
        recovery_extra_metadata = {
            **(recovery_extra_metadata if recovery_extra_metadata is not None else {}),
            "completed_at_source": "stale_recovery_sweep",
        }
    async with recovered_job_settlement_in_session(session, recovery_sources[candidate.job_id]) as settled_at:
        if settled_at is None:
            logger.warning(
                "Recovered background job has no retained transcript target",
                event="batch.recovered_source_target_missing",
                data={"job_id": candidate.job_id, "part_id": part_id},
            )
            return
        completed_part = await ExecutionService.complete_execution_part(
            part_id=part_id,
            output_data=output_data,
            error_info=error_info,
            status=status,
            extra_metadata=recovery_extra_metadata,
            completed_at=completion_instant,
            session=session,
        )
    if completed_part is None:
        raise ValueError(f"Background execution part not found: {part_id}")
    metadata_tenant_id = candidate.metadata.get("tenant_id")
    changed_conversations.add(
        (
            metadata_tenant_id if isinstance(metadata_tenant_id, str) else tenant_id,
            str(request_row.conversation_id),
        )
    )
    if status in {"completed", "failed"}:
        await _enqueue_recovered_follow_up(
            session,
            candidate,
            role=role,
            status=status,
            request_row=request_row,
            request_conversation_id=request_conversation_id,
            tool_call_id=tool_call_id,
            background_result=background_result,
            follow_up_outbox_rows=follow_up_outbox_rows,
        )


async def _complete_non_request_parts(session: Any, non_request_completions: dict[str, tuple[str, datetime]]) -> None:
    """Settle execution parts that have no request row, each at its own completion instant."""
    if not non_request_completions:
        return
    # One statement carrying each part's own completion instant, so
    # a sweep that settles several crashed jobs does not stamp them
    # all with the moment it happened to run.
    await session.execute(
        sa.text(_NON_REQUEST_COMPLETIONS_SQL),
        {
            "part_ids": list(non_request_completions),
            "statuses": [status for status, _instant in non_request_completions.values()],
            "completed_ats": [instant for _status, instant in non_request_completions.values()],
        },
    )


async def _settle_terminal_jobs(
    session: Any,
    terminal_candidates: list[_StaleAsyncRecoveryCandidate],
    terminal_job_ids: set[str],
    *,
    now: datetime,
    tenant_id: str | None,
    changed_conversations: ChangedConversations,
    follow_up_outbox_rows: FollowUpOutboxRows,
) -> int:
    """Settle the execution parts of terminal jobs this sweep marked; return how many jobs it settled."""
    recovered = 0
    terminal_part_ids = _owned_execution_part_ids(terminal_candidates, terminal_job_ids)
    request_rows_by_id = await _load_terminal_request_rows(session, terminal_part_ids)
    recovery_sources = await load_recovered_job_settlements_in_session(
        session,
        [
            candidate.job_id
            for candidate in terminal_candidates
            if candidate.job_id in terminal_job_ids
            and candidate.metadata.get("operation") in _BACKGROUND_COMPLETION_ROLES_BY_OPERATION
            and candidate.execution_call() is not None
        ],
    )
    non_request_completions: dict[str, tuple[str, datetime]] = {}
    for candidate in terminal_candidates:
        if candidate.job_id not in terminal_job_ids:
            continue
        recovered += 1
        # Only background tool and sub-agent jobs own an execution part by tool_call_id.
        operation: Any = candidate.metadata.get("operation")
        role = _BACKGROUND_COMPLETION_ROLES_BY_OPERATION.get(operation)
        execution_call = candidate.execution_call()
        if role is None or execution_call is None:
            continue
        tool_call_id, part_id = execution_call
        request_row = request_rows_by_id.get(part_id)
        if request_row is not None:
            await _settle_recovered_request(
                session,
                candidate,
                role=role,
                tool_call_id=tool_call_id,
                part_id=part_id,
                request_row=request_row,
                recovery_sources=recovery_sources,
                now=now,
                tenant_id=tenant_id,
                changed_conversations=changed_conversations,
                follow_up_outbox_rows=follow_up_outbox_rows,
            )
        else:
            if candidate.status is None:
                raise AssertionError("Terminal recovery candidate is missing a terminal status")
            recorded_completion_instant = candidate.last_item_processed_at
            non_request_completions[part_id] = (
                candidate.status,
                recorded_completion_instant if recorded_completion_instant is not None else now,
            )

    await _complete_non_request_parts(session, non_request_completions)
    return recovered


def _schedule_recovered_follow_ups(follow_up_outbox_rows: FollowUpOutboxRows) -> None:
    """Best-effort immediate apply of committed follow-up outbox rows; the outbox sweep retries the rest."""
    for outbox_id, payload in follow_up_outbox_rows:
        try:
            schedule_outbox_apply(outbox_id, HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, payload)
        except (ValueError, TypeError, RuntimeError) as exc:
            logger.warning(
                "Failed to schedule recovered background follow-up outbox apply",
                data={"outbox_id": outbox_id, "job_id": payload.get("job_id"), "error": str(exc)},
                event="batch.recovered_follow_up_schedule_failed",
            )


async def recover_stale_async_jobs(
    tenant_id: str | None = None,
    limit: int = STALE_RECOVERY_BATCH_SIZE,
) -> int:
    """Recover one bounded batch of stale async jobs left processing across restarts."""

    if limit <= 0:
        raise ValueError("Stale async recovery limit must be positive")
    if tenant_id is not None and tenant_id != get_current_tenant():
        raise ValueError("Stale recovery must target the active tenant database")
    db = await get_database()
    recovered = 0
    changed_conversations: ChangedConversations = set()
    follow_up_outbox_rows: FollowUpOutboxRows = []
    async with db.async_session_factory() as session:
        try:
            stale_jobs = await _select_stale_async_jobs_in_session(session, tenant_id=tenant_id, limit=limit)
            if not stale_jobs:
                await session.commit()
                return 0

            now = stale_jobs[0].observed_at
            recovered += await _quarantine_invalid_metadata_jobs(session, stale_jobs, now)
            stale_jobs = [row for row in stale_jobs if not row.invalid_metadata]
            if not stale_jobs:
                await session.commit()
                return recovered
            candidates = await _load_recovery_candidates(session, stale_jobs, tenant_id)

            requeue_candidates = [candidate for candidate in candidates if candidate.status is None]
            terminal_candidates = [candidate for candidate in candidates if candidate.status is not None]

            if requeue_candidates:
                recovered += await _requeue_stale_jobs(session, requeue_candidates, now, changed_conversations)

            terminal_job_ids: set[str] = set()
            if terminal_candidates:
                terminal_job_ids = await _mark_terminal_jobs(session, terminal_candidates, now)
            recovered += await _settle_terminal_jobs(
                session,
                terminal_candidates,
                terminal_job_ids,
                now=now,
                tenant_id=tenant_id,
                changed_conversations=changed_conversations,
                follow_up_outbox_rows=follow_up_outbox_rows,
            )

            await session.commit()
            _schedule_recovered_follow_ups(follow_up_outbox_rows)
            for changed_tenant_id, changed_conversation_id in changed_conversations:
                await notify_conversation_stream_changed(changed_conversation_id, tenant_id=changed_tenant_id)
            return recovered
        except Exception:
            await session.rollback()
            raise


__all__ = ["recover_stale_async_jobs"]
