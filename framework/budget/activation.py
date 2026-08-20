"""Bounded, resumable activation of canonical budget attribution.

Alembic installs only additive schema and capture triggers.  This module moves
legacy rows in small keyset batches, catches up writes that raced the snapshot,
builds reporting projections, and performs one short writer-fenced cutover.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timezone
import hashlib
import json
import time
from typing import Any

import sqlalchemy as sa

from framework.budget.context import BudgetContext, BudgetGuardrailIdentity, BudgetSubject
from framework.budget.identity import (
    canonical_budget_subject_key,
    canonical_reporting_lineage_key,
)
from framework.budget.policy import exact_usd
from framework.budget.rollups import (
    SettledUsageEvent,
    apply_usage_rollups_in_session,
    project_next_usage_rollup_batch_in_session,
)

MAX_ACTIVATION_BATCH_SIZE = 1000
_ACTIVATION_LOCK_KEY = 0x4146425544474554  # "AFBUDGET"


@dataclass(frozen=True, slots=True)
class BudgetActivationResult:
    state: str
    rows_backfilled: int = 0
    rollup_events_scanned: int = 0
    activated: bool = False
    waiting_on_legacy_outbox: int = 0


@dataclass(frozen=True, slots=True)
class BudgetBackfillResult:
    """One legacy-attribution batch that deliberately skips the cutover."""

    state: str
    rows_backfilled: int = 0
    exhausted: bool = False


@dataclass(frozen=True, slots=True)
class BudgetBackfillProgress:
    """Outcome of driving legacy attribution to exhaustion or a deadline."""

    state: str
    rows_backfilled: int
    elapsed_seconds: float
    outcome: str


def _legacy_context(tenant_name: str, user_id: str | None) -> BudgetContext:
    subject = BudgetSubject(
        provider="default",
        subjectType="tenant",
        subjectId=tenant_name,
    )
    identity = (
        BudgetGuardrailIdentity.resolved(
            subject,
            source_version="legacy-event-v1",
            user_id=user_id,
        )
        if user_id
        else None
    )
    return BudgetContext(
        provider="default",
        primarySubject=subject,
        guardrailIdentity=identity,
    )


async def _try_activation_lock(session: Any) -> bool:
    return bool(
        await session.scalar(
            sa.text("SELECT pg_try_advisory_xact_lock(:lock_key)"),
            {"lock_key": _ACTIVATION_LOCK_KEY},
        )
    )


async def _state_for_update(session: Any) -> dict[str, Any]:
    row = (
        (
            await session.execute(
                sa.text(
                    """
                SELECT state, rows_backfilled, rows_replayed, policy_digest
                FROM budget_schema_state
                WHERE singleton_id = 1
                FOR UPDATE
                """
                )
            )
        )
        .mappings()
        .one()
    )
    return dict(row)


async def _backfill_legacy_usage_batch(session: Any, *, limit: int) -> int:
    policy = (
        (
            await session.execute(
                sa.text(
                    """
                SELECT active.policy_id, active.active_version, version.policy_digest
                FROM budget_policy_active active
                JOIN budget_policy_versions version
                  ON version.policy_id = active.policy_id
                 AND version.version = active.active_version
                WHERE active.policy_id = 'default'
                """
                )
            )
        )
        .mappings()
        .one()
    )
    source_rows = (
        (
            await session.execute(
                sa.text(
                    """
                SELECT id, tenant_name, user_id, created_at, usage_event_key,
                       provider, model_name, agent_id, service_tier,
                       total_cost_usd, input_tokens, output_tokens, cached_tokens,
                       cache_write_tokens, reasoning_tokens
                FROM llm_usage_events
                WHERE budget_subject_key IS NULL
                ORDER BY created_at, id
                FOR UPDATE SKIP LOCKED
                LIMIT :limit
                """
                ),
                {"limit": limit},
            )
        )
        .mappings()
        .all()
    )
    if not source_rows:
        return 0

    updates: list[dict[str, object]] = []
    rollup_events: list[SettledUsageEvent] = []
    subjects: dict[str, dict[str, str]] = {}
    lineage_rows: dict[str, list[object]] = {}
    for row in source_rows:
        tenant_name = str(row["tenant_name"])
        user_id = str(row["user_id"]) if row["user_id"] is not None else None
        context = _legacy_context(tenant_name, user_id)
        subject_key = canonical_budget_subject_key(context)
        lineage_key = canonical_reporting_lineage_key(context)
        context_document = context.model_dump(mode="json", by_alias=True)
        subjects[subject_key] = {
            "subject_key": subject_key,
            "provider": "default",
            "subject_type": "tenant",
            "subject_id": tenant_name,
        }
        lineage_rows[lineage_key] = []
        usage_event_key = str(row["usage_event_key"] or f"legacy:{row['id']}")
        updates.append(
            {
                "id": str(row["id"]),
                "usage_event_key": usage_event_key,
                "period_start": row["created_at"].astimezone(timezone.utc).date().replace(day=1).isoformat(),
                "subject_key": subject_key,
                "policy_id": str(policy["policy_id"]),
                "policy_version": int(policy["active_version"]),
                "policy_digest": str(policy["policy_digest"]),
                "context": context_document,
                "model_name": str(row["model_name"]),
            }
        )
        rollup_events.append(
            SettledUsageEvent(
                event_id=row["id"],
                usage_event_key=usage_event_key,
                created_at=row["created_at"],
                subject_key=subject_key,
                attribution_subject_key=subject_key,
                budget_context_snapshot=context_document,
                provider=str(row["provider"]),
                served_model_name=str(row["model_name"]),
                operation_name="legacy",
                service_tier=(str(row["service_tier"]) if row["service_tier"] else None),
                agent_id=(str(row["agent_id"]) if row["agent_id"] else None),
                total_cost_usd=exact_usd(row["total_cost_usd"]),
                input_tokens=int(row["input_tokens"]),
                output_tokens=int(row["output_tokens"]),
                cached_tokens=int(row["cached_tokens"]),
                cache_write_tokens=int(row["cache_write_tokens"]),
                reasoning_tokens=int(row["reasoning_tokens"]),
            )
        )

    await session.execute(
        sa.text(
            """
            WITH rows AS (
                SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                    subject_key text, provider text, subject_type text, subject_id text
                )
            )
            INSERT INTO budget_subjects (subject_key, provider, subject_type, subject_id)
            SELECT subject_key, provider, subject_type, subject_id FROM rows
            ON CONFLICT (subject_key) DO NOTHING
            """
        ),
        {"rows": json.dumps(list(subjects.values()), separators=(",", ":"), sort_keys=True)},
    )
    await session.execute(
        sa.text(
            """
            WITH rows AS (
                SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                    lineage_key text, lineage_document jsonb
                )
            )
            INSERT INTO budget_reporting_lineages (
                lineage_key, schema_version, lineage_document
            )
            SELECT lineage_key, 1, lineage_document FROM rows
            ON CONFLICT (lineage_key) DO NOTHING
            """
        ),
        {
            "rows": json.dumps(
                [{"lineage_key": key, "lineage_document": document} for key, document in lineage_rows.items()],
                separators=(",", ":"),
                sort_keys=True,
            )
        },
    )
    await session.execute(
        sa.text(
            """
            WITH rows AS (
                SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                    id uuid, usage_event_key text, period_start date, subject_key text,
                    policy_id text, policy_version bigint, policy_digest text,
                    context jsonb, model_name text
                )
            )
            UPDATE llm_usage_events event
            SET usage_event_key = COALESCE(event.usage_event_key, rows.usage_event_key),
                budget_provider = 'default',
                budget_subject_type = 'tenant',
                budget_subject_id = event.tenant_name,
                budget_subject_key = rows.subject_key,
                attribution_provider = 'default',
                attribution_subject_type = 'tenant',
                attribution_subject_id = event.tenant_name,
                attribution_subject_key = rows.subject_key,
                budget_period_start = rows.period_start,
                budget_policy_id = rows.policy_id,
                budget_policy_version = rows.policy_version,
                budget_policy_digest = rows.policy_digest,
                budget_reporting_lineage = '[]'::jsonb,
                budget_context_snapshot = rows.context,
                requested_model_name = COALESCE(event.requested_model_name, rows.model_name),
                resolved_model_name = COALESCE(event.resolved_model_name, rows.model_name),
                served_model_name = COALESCE(event.served_model_name, rows.model_name),
                operation_name = COALESCE(event.operation_name, 'legacy')
            FROM rows
            WHERE event.id = rows.id AND event.budget_subject_key IS NULL
            """
        ),
        {"rows": json.dumps(updates, separators=(",", ":"), sort_keys=True)},
    )
    await apply_usage_rollups_in_session(session, events=tuple(rollup_events))
    ids = [str(row["id"]) for row in source_rows]
    await session.execute(
        sa.text(
            """
            UPDATE budget_legacy_capture
            SET processed_at = now()
            WHERE source_table = 'llm_usage_events'
              AND source_id = ANY(CAST(:source_ids AS text[]))
            """
        ),
        {"source_ids": ids},
    )
    await session.execute(
        sa.text(
            """
            UPDATE budget_schema_state
            SET state = 'backfilling',
                rows_backfilled = rows_backfilled + :count,
                source_cursor = CAST(:cursor AS jsonb),
                updated_at = now()
            WHERE singleton_id = 1
            """
        ),
        {
            "count": len(updates),
            "cursor": json.dumps(
                {
                    "created_at": source_rows[-1]["created_at"].isoformat(),
                    "id": str(source_rows[-1]["id"]),
                },
                separators=(",", ":"),
            ),
        },
    )
    return len(updates)


async def _pending_legacy_outbox(session: Any) -> int:
    return int(
        await session.scalar(
            sa.text(
                """
                SELECT count(*)
                FROM persistence_outbox
                WHERE handler = 'record_llm_usage'
                  AND usage_budget_subject_key IS NULL
                """
            )
        )
        or 0
    )


async def _activate_with_writer_fence(session: Any) -> bool:
    # The reconciliation aggregate intentionally runs before the short writer
    # fence. A legacy write that commits after this snapshot leaves a NULL
    # projection and makes the fenced validation retry instead of activating
    # from stale totals.
    totals = (
        (
            await session.execute(
                sa.text(
                    """
                SELECT count(*) AS event_count,
                       COALESCE(sum(total_cost_usd), 0)::text AS total_cost
                FROM llm_usage_events
                """
                )
            )
        )
        .mappings()
        .one()
    )
    digest = hashlib.sha256(
        json.dumps(
            [int(totals["event_count"]), str(totals["total_cost"])],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    # These locks are acquired only for the final constant-time cutover. They
    # wait for pre-fence writers, then prevent a legacy insert from committing
    # between validation and the active marker.
    await session.execute(sa.text("LOCK TABLE llm_usage_events IN SHARE ROW EXCLUSIVE MODE"))
    await session.execute(sa.text("LOCK TABLE persistence_outbox IN SHARE ROW EXCLUSIVE MODE"))
    await session.execute(
        sa.text(
            """
            UPDATE budget_schema_state
            SET state = 'cutover_fenced', updated_at = now()
            WHERE singleton_id = 1
            """
        )
    )
    has_legacy_events = bool(
        await session.scalar(
            sa.text(
                """
                SELECT EXISTS (
                    SELECT 1 FROM llm_usage_events
                    WHERE budget_subject_key IS NULL LIMIT 1
                )
                """
            )
        )
    )
    pending_outbox = await _pending_legacy_outbox(session)
    if has_legacy_events or pending_outbox:
        await session.execute(
            sa.text(
                """
                UPDATE budget_schema_state
                SET state = 'backfilling', updated_at = now()
                WHERE singleton_id = 1
                """
            )
        )
        return False

    await session.execute(
        sa.text(
            """
            UPDATE budget_schema_state
            SET state = 'active',
                compatible_writer_generation = owner_generation,
                reconciliation_digest = :digest,
                activated_at = now(),
                lease_owner = NULL,
                lease_expires_at = NULL,
                updated_at = now()
            WHERE singleton_id = 1 AND state = 'cutover_fenced'
            """
        ),
        {"digest": digest},
    )
    return True


async def advance_budget_schema_activation_in_session(
    session: Any,
    *,
    batch_size: int = 500,
) -> BudgetActivationResult:
    """Advance at most one bounded activation step for one tenant database."""

    if batch_size <= 0 or batch_size > MAX_ACTIVATION_BATCH_SIZE:
        raise ValueError(f"batch_size must be between 1 and {MAX_ACTIVATION_BATCH_SIZE}")
    if not await _try_activation_lock(session):
        return BudgetActivationResult(state="leased")
    state = await _state_for_update(session)
    current = str(state["state"])
    if current == "active":
        return BudgetActivationResult(state=current, activated=True)
    if current == "failed":
        return BudgetActivationResult(state=current)

    if current in {"schema_ready", "capture_ready", "backfilling", "catching_up"}:
        backfilled = await _backfill_legacy_usage_batch(session, limit=batch_size)
        if backfilled:
            return BudgetActivationResult(state="backfilling", rows_backfilled=backfilled)
        waiting = await _pending_legacy_outbox(session)
        if waiting:
            await session.execute(
                sa.text(
                    """
                    UPDATE budget_schema_state
                    SET state = 'catching_up', updated_at = now()
                    WHERE singleton_id = 1
                    """
                )
            )
            return BudgetActivationResult(
                state="catching_up",
                waiting_on_legacy_outbox=waiting,
            )
        await session.execute(
            sa.text(
                """
                UPDATE budget_legacy_capture capture
                SET processed_at = now()
                WHERE processed_at IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM llm_usage_events event
                      WHERE capture.source_table = 'llm_usage_events'
                        AND event.id::text = capture.source_id
                        AND event.budget_subject_key IS NULL
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM persistence_outbox outbox
                      WHERE capture.source_table = 'persistence_outbox'
                        AND outbox.id::text = capture.source_id
                        AND outbox.handler = 'record_llm_usage'
                        AND outbox.usage_budget_subject_key IS NULL
                  )
                """
            )
        )
        await session.execute(
            sa.text(
                """
                UPDATE budget_schema_state
                SET state = 'validating', updated_at = now()
                WHERE singleton_id = 1
                """
            )
        )
        current = "validating"

    if current == "validating":
        rollup = await project_next_usage_rollup_batch_in_session(session, limit=batch_size)
        if rollup.scanned_events:
            return BudgetActivationResult(
                state="validating",
                rollup_events_scanned=rollup.scanned_events,
            )
        activated = await _activate_with_writer_fence(session)
        return BudgetActivationResult(
            state="active" if activated else "backfilling",
            activated=activated,
        )

    if current == "cutover_fenced":
        activated = await _activate_with_writer_fence(session)
        return BudgetActivationResult(
            state="active" if activated else "backfilling",
            activated=activated,
        )
    raise RuntimeError(f"Unsupported budget schema activation state: {current}")


async def backfill_legacy_budget_usage_in_session(
    session: Any,
    *,
    batch_size: int = MAX_ACTIVATION_BATCH_SIZE,
) -> BudgetBackfillResult:
    """Attribute one batch of legacy usage without attempting the cutover.

    Deploy-time callers run this while the previous release is still writing
    legacy rows, so it deliberately stops short of the writer-fenced cutover.
    That step installs the fence that rejects legacy writes, and it is only
    correct once no legacy writer is left -- which is exactly what the
    post-deploy scheduled job waits for.
    """

    if batch_size <= 0 or batch_size > MAX_ACTIVATION_BATCH_SIZE:
        raise ValueError(f"batch_size must be between 1 and {MAX_ACTIVATION_BATCH_SIZE}")
    if not await _try_activation_lock(session):
        return BudgetBackfillResult(state="leased")
    state = await _state_for_update(session)
    current = str(state["state"])
    if current in {"active", "failed"}:
        return BudgetBackfillResult(state=current, exhausted=True)
    backfilled = await _backfill_legacy_usage_batch(session, limit=batch_size)
    return BudgetBackfillResult(
        state="backfilling" if backfilled else current,
        rows_backfilled=backfilled,
        exhausted=backfilled == 0,
    )


async def drive_legacy_budget_backfill(
    session_factory: Callable[[], Any],
    *,
    batch_size: int = MAX_ACTIVATION_BATCH_SIZE,
    deadline_seconds: float = 1200.0,
    on_progress: Callable[[int, float], None] | None = None,
    progress_every: int = 25_000,
) -> BudgetBackfillProgress:
    """Attribute legacy usage until it is exhausted or the deadline elapses.

    Returns rather than raises when the deadline is reached: the caller is a
    deploy step, and blocking a release forever is worse than letting the
    scheduled job finish the remainder.
    """

    if deadline_seconds <= 0:
        raise ValueError(f"deadline_seconds must be positive, got {deadline_seconds!r}")
    if progress_every <= 0:
        raise ValueError(f"progress_every must be positive, got {progress_every!r}")
    started = time.monotonic()
    rows = 0
    announced = 0
    state = "unknown"
    while True:
        if time.monotonic() - started >= deadline_seconds:
            return BudgetBackfillProgress(
                state=state,
                rows_backfilled=rows,
                elapsed_seconds=time.monotonic() - started,
                outcome="deadline",
            )
        async with session_factory() as session, session.begin():
            result = await backfill_legacy_budget_usage_in_session(session, batch_size=batch_size)
        state = result.state
        rows += result.rows_backfilled
        if on_progress is not None and rows - announced >= progress_every:
            announced = rows
            on_progress(rows, time.monotonic() - started)
        if result.state == "leased":
            # Another worker already holds the activation lease and is making
            # the same progress; racing it would only contend on the lock.
            return BudgetBackfillProgress(
                state=state,
                rows_backfilled=rows,
                elapsed_seconds=time.monotonic() - started,
                outcome="leased",
            )
        if result.exhausted:
            return BudgetBackfillProgress(
                state=state,
                rows_backfilled=rows,
                elapsed_seconds=time.monotonic() - started,
                outcome="exhausted",
            )


__all__ = [
    "BudgetActivationResult",
    "BudgetBackfillProgress",
    "BudgetBackfillResult",
    "MAX_ACTIVATION_BATCH_SIZE",
    "advance_budget_schema_activation_in_session",
    "backfill_legacy_budget_usage_in_session",
    "drive_legacy_budget_backfill",
]
