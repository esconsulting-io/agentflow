"""Select pending jobs and recover abandoned work under the queue's existing lease rules."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from agentflow_core.batch.job_items import _attach_request_payload
from agentflow_core.database.connection import get_database
from agentflow_core.database.dml_result import affected_rows
from agentflow_core.database.job_control.job_identity import (
    _INTERNAL_WAKE_OPERATIONS,
    BACKGROUND_FOLLOW_UP_OPERATION,
    SUBTREE_CANCELLATION_OPERATION,
)
from agentflow_core.database.queue_claim import skip_locked_claim
from agentflow_core.job_control.job_metadata import parse_metadata_dict
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


logger = get_logger()

ASYNC_JOB_OPERATIONS = {
    BACKGROUND_FOLLOW_UP_OPERATION,
    "child_message_wake",
    "agent_message_wake",
    SUBTREE_CANCELLATION_OPERATION,
    "sub_agent_async",
    "tool_async",
    "goal_check_now",
    "goal_continuation_follow_up",
    "goal_progress_follow_up",
    "goal_start_follow_up",
    "goal_timer",
    "agent_lab_recommendation",
    "slide_deck_prepare",
    "evaluation_run",
}
SELF_MANAGED_JOB_MARKER = "request_task"
FAIL_ON_STALE_RECOVERY_POLICY = "fail"
# Internal root wakes heartbeat every 30s; a short lease recovers a dead worker's wake quickly.
STALE_RECOVERY_BATCH_SIZE = 100


def _sql_string_set(values: Iterable[str]) -> str:
    return "(" + ", ".join(f"'{value}'" for value in sorted(values)) + ")"


_ASYNC_JOB_OPERATIONS_SQL = _sql_string_set(ASYNC_JOB_OPERATIONS)
# Public task access and routing are narrower than crash recovery: every shared
# short-lease wake must consume the same finite recovery budget.
_ASYNC_RECOVERY_OPERATIONS = frozenset(ASYNC_JOB_OPERATIONS) | _INTERNAL_WAKE_OPERATIONS
_ASYNC_RECOVERY_OPERATIONS_SQL = _sql_string_set(_ASYNC_RECOVERY_OPERATIONS)


# Kept in sync with the queue expression index introduced by 0400.
_INTERACTIVE_QUEUE_ORDER = (
    "CASE WHEN operation IN ('artifact_action_follow_up', 'background_completion_follow_up', "
    "'child_message_wake', 'goal_check_now', 'question_answer_follow_up', 'slack_turn', 'teams_turn') "
    "THEN 0 ELSE 1 END"
)


async def get_pending_jobs(
    limit: int = 10,
    include_request_payload: bool = True,
    *,
    prefer_interactive: bool = False,
    session: AsyncSession | None = None,
) -> list[dict[str, Any]]:
    """
    Get pending (queued) jobs from the bound tenant database.

    Args:
        limit: Maximum number of jobs to return
        include_request_payload: Include the serialized item payloads with
            each job. Workers set this false so polling stays cheap for very
            large queued jobs; processors fetch only pending rows after they
            claim a job.

    Returns:
        List of pending job dicts
    """
    clauses = ["status = 'queued'", "(run_after IS NULL OR run_after <= statement_timestamp())"]
    params: dict[str, Any] = {"limit": limit}
    where_clause = " AND ".join(clauses)
    ordering = f"{_INTERACTIVE_QUEUE_ORDER}, created_at, id" if prefer_interactive else "created_at, id"

    db = await get_database()
    async with session_scope(db, session) as session:
        result = await session.execute(
            sa.text(
                f"""
                SELECT id, created_by_user_id, status, claim_generation,
                       total_items, processed_items, created_at,
                       run_after, started_at, claim_started_at, heartbeat_at,
                       lease_expires_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE {where_clause}
                ORDER BY {ordering}
                LIMIT :limit
                """  # noqa: S608  # QRY-5[literal-fragment]: `where_clause` joins literal predicates; `ordering` is `_INTERACTIVE_QUEUE_ORDER` or a literal
            ),
            params,
        )

        rows = result.fetchall()
        jobs = []
        for row in rows:
            job = dict(row._mapping)
            if include_request_payload:
                job = await _attach_request_payload(session, job)
            else:
                job["metadata"] = parse_metadata_dict(job.get("metadata")) or {}
            jobs.append(job)

        return jobs


async def get_batch_queue_depth(*, session: AsyncSession | None = None) -> dict[str, Any]:
    """Return queued batch-job depth for the bound tenant database."""

    db = await get_database()
    async with session_scope(db, session) as session:
        result = await session.execute(
            sa.text(
                """
                SELECT COUNT(*) AS pending,
                       MIN(created_at) AS oldest_pending_at
                FROM batch_jobs
                WHERE status = 'queued'
                """
            )
        )
        row = result.mappings().one()
        return {
            "pending": int(row["pending"] or 0),
            "oldest_pending_at": row["oldest_pending_at"],
        }


async def defer_queued_job_if_generation(
    *, job_id: str, claim_generation: int, delay_seconds: int, session: AsyncSession | None = None
) -> bool:
    """Delay a transient preclaim failure without spending attempts or changing ownership."""
    if type(claim_generation) is not int or claim_generation < 0:
        raise ValueError("claim_generation must be non-negative")
    if type(delay_seconds) is not int or delay_seconds <= 0:
        raise ValueError("delay_seconds must be positive")
    db = await get_database()
    async with write_scope(db, session) as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET run_after = statement_timestamp() + CAST(:delay_seconds AS double precision) * INTERVAL '1 second'
                WHERE id = :job_id AND status = 'queued' AND claim_generation = :claim_generation
                """
            ),
            {
                "job_id": job_id,
                "claim_generation": claim_generation,
                "delay_seconds": delay_seconds,
            },
        )
        return (affected_rows(result) or 0) > 0


async def fail_unfinished_job_if_stale(
    *,
    job_id: str,
    error: str,
    stale_after_seconds: float,
    session: AsyncSession | None = None,
) -> bool:
    """Terminalize a queued or processing job whose owner missed its deadline."""
    if stale_after_seconds <= 0:
        raise ValueError("Stale job timeout must be positive")
    db = await get_database()
    async with write_scope(db, session) as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'failed',
                    processed_items = total_items,
                    completed_at = statement_timestamp(),
                    error = :error,
                    claim_token = NULL,
                    claim_started_at = NULL,
                    claim_owner_id = NULL,
                    lease_expires_at = NULL,
                    heartbeat_at = NULL,
                    abandonment_reason = 'deadline_expired'
                WHERE id = :job_id
                  AND status IN ('queued', 'processing')
                  AND COALESCE(started_at, created_at) < statement_timestamp()
                      - CAST(:stale_after_seconds AS double precision) * INTERVAL '1 second'
                """
            ),
            {"job_id": job_id, "stale_after_seconds": stale_after_seconds, "error": error},
        )
    return (affected_rows(result) or 0) > 0


async def recover_stale_batch_jobs(
    limit: int = STALE_RECOVERY_BATCH_SIZE,
    *,
    session: AsyncSession | None = None,
) -> int:
    """Recover non-async batch jobs whose persisted processing lease expired.

    Covers the case where a worker crashes after mark_processing but before completing the job. Self-managed
    request-task jobs are terminally failed because the batch worker cannot safely replay them; worker-owned jobs
    are reset to 'queued'. Async jobs and shared short-lease root wakes have their own bounded recovery path in
    recover_stale_async_jobs.
    """
    if limit <= 0:
        raise ValueError("Stale recovery limit must be positive")
    managed_error = "Background job did not report completion before the stale timeout"
    provider_unknown_error = "Provider submission outcome is unknown after the processing lease expired"
    db = await get_database()
    async with write_scope(db, session) as session:
        stale_result = await session.execute(
            skip_locked_claim(
                f"""
                SELECT id
                FROM batch_jobs
                WHERE status = 'processing'
                  AND lease_expires_at < statement_timestamp()
                  AND (
                      operation IS NULL
                      OR operation NOT IN {_ASYNC_RECOVERY_OPERATIONS_SQL}
                  )
                ORDER BY lease_expires_at, id
                LIMIT :limit
                FOR UPDATE SKIP LOCKED
                """  # noqa: S608  # QRY-5[literal-fragment]: `_ASYNC_RECOVERY_OPERATIONS_SQL` is built from a fixed operation set
            ),
            {"limit": limit},
        )
        stale_job_ids = [str(row.id) for row in stale_result.fetchall()]
        if not stale_job_ids:
            return 0
        provider_result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                    SET status = 'submission_unknown',
                        error = :provider_unknown_error,
                        completed_at = NULL,
                        claim_token = NULL,
                        claim_started_at = NULL,
                        lease_expires_at = NULL,
                        heartbeat_at = NULL,
                        abandonment_reason = 'provider_submission_outcome_unknown'
                    WHERE status = 'processing'
                      AND id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                      AND metadata->'config'->>'execution_mode' = 'provider_batch'
                      AND jsonb_typeof(metadata->'provider_batch_submission') = 'object'
                    RETURNING id
                """
            ),
            {
                "job_ids": stale_job_ids,
                "provider_unknown_error": provider_unknown_error,
            },
        )
        ambiguous_provider_jobs = len(provider_result.fetchall())
        managed_result = await session.execute(
            sa.text(
                """
                WITH stale_jobs AS (
                    UPDATE batch_jobs
                    SET status = 'failed',
                        error = :managed_error,
                        processed_items = total_items,
                        completed_at = statement_timestamp(),
                        claim_token = NULL,
                        claim_started_at = NULL,
                        lease_expires_at = NULL,
                        heartbeat_at = NULL,
                        abandonment_reason = 'lease_expired'
                    WHERE status = 'processing'
                      AND id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                      AND (
                          metadata->'config'->>'managed_by' = :managed_by
                          OR metadata->'config'->>'stale_recovery_policy' = :fail_recovery_policy
                      )
                    RETURNING id
                ), failed_items AS (
                    UPDATE batch_job_items
                    SET status = 'failed',
                        error = :managed_error,
                        processed_at = statement_timestamp()
                    WHERE job_id IN (SELECT id FROM stale_jobs)
                      AND status IN ('pending', 'processing')
                    RETURNING job_id
                )
                SELECT
                    (SELECT COUNT(*) FROM stale_jobs) AS failed_count,
                    (SELECT COUNT(*) FROM failed_items) AS failed_item_count
                """
            ),
            {
                "job_ids": stale_job_ids,
                "managed_error": managed_error,
                "managed_by": SELF_MANAGED_JOB_MARKER,
                "fail_recovery_policy": FAIL_ON_STALE_RECOVERY_POLICY,
            },
        )
        managed_counts = managed_result.mappings().one()
        failed_managed = int(managed_counts["failed_count"] or 0)
        failed_managed_items = int(managed_counts["failed_item_count"] or 0)
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'queued',
                    started_at = NULL,
                    claim_token = NULL,
                    claim_started_at = NULL,
                    lease_expires_at = NULL,
                    heartbeat_at = NULL,
                    abandonment_reason = 'lease_expired'
                WHERE status = 'processing'
                  AND id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                  AND COALESCE(metadata->'config'->>'managed_by', '') <> :managed_by
                  AND COALESCE(metadata->'config'->>'stale_recovery_policy', '') <> :fail_recovery_policy
                  AND NOT (
                      COALESCE(metadata->'config'->>'execution_mode', '') = 'provider_batch'
                      AND COALESCE(jsonb_typeof(metadata->'provider_batch_submission'), '') = 'object'
                  )
                """
            ),
            {
                "job_ids": stale_job_ids,
                "managed_by": SELF_MANAGED_JOB_MARKER,
                "fail_recovery_policy": FAIL_ON_STALE_RECOVERY_POLICY,
            },
        )
        recovered = int(affected_rows(result) or 0)
    if recovered or failed_managed or ambiguous_provider_jobs:
        logger.info(
            f"Recovered {recovered} stale batch job(s) and failed {failed_managed} non-replayable "
            f"background job(s) with {failed_managed_items} item(s)"
        )
    return recovered + failed_managed + ambiguous_provider_jobs


async def _select_stale_async_jobs_in_session(session: Any, *, limit: int) -> list[Any]:
    """Lock one bounded batch of expired async jobs, plus expired jobs whose metadata is corrupt."""
    invalid_metadata_sql = f"""(
                jsonb_typeof(metadata) IS DISTINCT FROM 'object'
                OR operation IS NULL
                OR (operation IN {_ASYNC_RECOVERY_OPERATIONS_SQL} AND (
                    jsonb_typeof(metadata->'config') IS DISTINCT FROM 'object'))
            )"""
    result = await session.execute(
        skip_locked_claim(
            f"""
                    SELECT id, total_items, metadata, started_at, failed_attempts, statement_timestamp() AS observed_at,
                           {invalid_metadata_sql} AS invalid_metadata
                    FROM batch_jobs
                    WHERE status = 'processing'
                      AND lease_expires_at < statement_timestamp()
                      AND (operation IN {_ASYNC_RECOVERY_OPERATIONS_SQL}
                           OR {invalid_metadata_sql})
                    ORDER BY started_at ASC, id ASC
                    LIMIT :limit
                    FOR UPDATE SKIP LOCKED
                    """  # noqa: S608  # QRY-5[literal-fragment]: `invalid_metadata_sql` is a literal; `_ASYNC_RECOVERY_OPERATIONS_SQL` is a fixed operation set
        ),
        {"limit": limit},
    )
    return result.fetchall()
