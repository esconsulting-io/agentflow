"""Real PostgreSQL proof that the retired budget fence stays out of exact usage writes.

The canonical budget runtime is retired. What has to hold afterwards is narrow
and load bearing: every tenant, whichever activation state 0195 left it in, can
record a current exact-charge event, and the migration that gets it there does
not take the locks that caused the incident.
"""

from __future__ import annotations

from decimal import Decimal
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.fixtures.prerequisites import require_env
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
    seed_settled_reporting_attempt,
    truncate_exact_usage_events,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

RETIRED_JOB_TYPES = (
    "budget_period_partitions",
    "budget_schema_activation",
    "budget_usage_rollup",
    "budget_counter_reconciliation",
    "budget_redis_recovery",
)


def _database_url() -> str:
    value = require_env("BUDGET_TEST_DATABASE_URL", "budget storage runs against PostgreSQL")
    return value.replace("postgresql://", "postgresql+asyncpg://", 1)


async def _insert_exact_usage(session, tenant_name: str) -> uuid.UUID:
    event_id = uuid.uuid4()
    total_cost = Decimal("0.25")
    fields = canonical_usage_params(tenant_name=tenant_name, created_at=None, total_cost_usd=total_cost)
    key = "retired-activation-" + event_id.hex
    await seed_settled_reporting_attempt(
        session,
        key=key,
        digest=fields["usage_event_digest"],
        tenant=tenant_name,
        subject=fields["budget_subject_key"],
        period=fields["budget_period_start"],
        provider="openai",
        model="openai/gpt-test",
        total=total_cost,
    )
    await session.execute(
        sa.text(
            f"""
            INSERT INTO llm_usage_events (
                id, usage_event_key, created_at, tenant_name, user_id, principal_type, provider,
                model_name, input_tokens, output_tokens, input_cost_usd,
                output_cost_usd, total_cost_usd, pricing_version, success,
                metadata, pricing_basis, {CANONICAL_USAGE_COLUMNS_SQL}
            ) VALUES (
                :id, :key, now(), :tenant_name, 'user-1', 'human', 'openai',
                'openai/gpt-test', 10, 5, :total_cost, 0, :total_cost,
                'exact-v1', TRUE, '{{}}'::jsonb, '{{}}'::jsonb,
                {CANONICAL_USAGE_VALUES_SQL}
            )
            """
        ),
        {
            "id": event_id,
            "tenant_name": tenant_name,
            "total_cost": total_cost,
            **fields,
            "key": key,
        },
    )
    return event_id


@pytest.mark.parametrize("schema_state", ["active", "capture_ready"])
async def test_exact_usage_writes_ignore_retired_budget_activation_state(
    schema_state: str,
) -> None:
    """0195 marks a database with no usage ``active`` immediately.

    Such a tenant was fenced from creation, so if 0199 left the capture triggers
    in place the current exact writer would be rejected on its first request.
    ``capture_ready`` covers tenants that carried history before retirement.
    """

    engine = create_async_engine(_database_url())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    tenant_name = f"revert-{schema_state}-{suffix}"
    event_id: uuid.UUID | None = None
    prior_state: str | None = None
    try:
        async with sessions() as session, session.begin():
            prior_state = await session.scalar(sa.text("SELECT state FROM budget_schema_state WHERE singleton_id = 1"))
            await session.execute(
                sa.text("UPDATE budget_schema_state SET state = :state WHERE singleton_id = 1"),
                {"state": schema_state},
            )

        async with sessions() as session, session.begin():
            event_id = await _insert_exact_usage(session, tenant_name)

        async with sessions() as session:
            recorded = await session.scalar(
                sa.text("SELECT total_cost_usd FROM llm_usage_events WHERE id = :id"),
                {"id": event_id},
            )
        assert recorded == Decimal("0.25"), "the exact usage writer was fenced"
    finally:
        try:
            async with sessions() as session, session.begin():
                if event_id is not None:
                    await truncate_exact_usage_events(session)
                if prior_state is not None:
                    await session.execute(
                        sa.text("UPDATE budget_schema_state SET state = :state WHERE singleton_id = 1"),
                        {"state": prior_state},
                    )
        finally:
            await engine.dispose()


async def test_capture_triggers_are_gone_so_nothing_can_refence_writes() -> None:
    engine = create_async_engine(_database_url())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as session:
            remaining = await session.scalar(
                sa.text(
                    """
                    SELECT count(*) FROM pg_trigger
                    WHERE NOT tgisinternal
                      AND tgname IN (
                          'llm_usage_events_budget_capture',
                          'persistence_outbox_budget_capture'
                      )
                    """
                )
            )
        assert int(remaining or 0) == 0
    finally:
        await engine.dispose()


async def test_retired_budget_jobs_are_deactivated_not_deleted() -> None:
    """Deactivation stops dispatch while keeping history and the rollback path."""

    engine = create_async_engine(_database_url())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as session, session.begin():
            # Simulate a tenant that 0195 had already seeded with the jobs.
            await session.execute(
                sa.text(
                    """
                    INSERT INTO scheduled_jobs
                        (id, job_type, schedule, timezone, active, next_run_at, created_at, updated_at)
                    SELECT gen_random_uuid(), job_type, '* * * * *', 'UTC', true, now(), now(), now()
                    FROM unnest(CAST(:job_types AS text[])) AS job_type
                    ON CONFLICT (job_type) DO UPDATE SET active = true, next_run_at = now()
                    """
                ),
                {"job_types": list(RETIRED_JOB_TYPES)},
            )

        # Re-running the migration's statement must be idempotent.
        for _ in range(2):
            async with sessions() as session, session.begin():
                await session.execute(
                    sa.text(
                        """
                        UPDATE scheduled_jobs
                        SET active = false, next_run_at = NULL, updated_at = now()
                        WHERE job_type = ANY(CAST(:job_types AS text[]))
                          AND active
                        """
                    ),
                    {"job_types": list(RETIRED_JOB_TYPES)},
                )

        async with sessions() as session:
            rows = (
                (
                    await session.execute(
                        sa.text(
                            """
                            SELECT active, next_run_at FROM scheduled_jobs
                            WHERE job_type = ANY(CAST(:job_types AS text[]))
                            """
                        ),
                        {"job_types": list(RETIRED_JOB_TYPES)},
                    )
                )
                .mappings()
                .all()
            )
        # History preserved, dispatch stopped.
        assert len(rows) == len(RETIRED_JOB_TYPES)
        assert all(row["active"] is False and row["next_run_at"] is None for row in rows)
    finally:
        try:
            async with sessions() as session, session.begin():
                await session.execute(
                    sa.text("DELETE FROM scheduled_jobs WHERE job_type = ANY(CAST(:job_types AS text[]))"),
                    {"job_types": list(RETIRED_JOB_TYPES)},
                )
        finally:
            await engine.dispose()


async def test_a_failed_lock_attempt_holds_no_locks_on_either_table() -> None:
    """0199 must never hold one usage table locked while retrying the other.

    Locks live for the whole transaction, not the savepoint that took them, and
    Alembic wraps the migration in one transaction. Taking them per table would
    have held ACCESS EXCLUSIVE on ``llm_usage_events`` for the entire retry loop
    against ``persistence_outbox`` -- the lock queue that caused the incident.
    """

    engine = create_async_engine(_database_url())
    contender = create_async_engine(_database_url())
    observer = create_async_engine(_database_url())
    try:
        async with contender.connect() as blocking:
            # Hold persistence_outbox so the second NOWAIT lock cannot be taken.
            await blocking.execute(sa.text("BEGIN"))
            await blocking.execute(sa.text("LOCK TABLE persistence_outbox IN ACCESS SHARE MODE"))

            async with engine.connect() as migrating:
                await migrating.execute(sa.text("BEGIN"))
                failed = False
                try:
                    # Exactly what the migration does: both locks, one savepoint.
                    await migrating.execute(sa.text("SAVEPOINT drop_attempt"))
                    await migrating.execute(sa.text("LOCK TABLE llm_usage_events IN ACCESS EXCLUSIVE MODE NOWAIT"))
                    await migrating.execute(sa.text("LOCK TABLE persistence_outbox IN ACCESS EXCLUSIVE MODE NOWAIT"))
                except DBAPIError:
                    # asyncpg raises LockNotAvailableError, wrapped by SQLAlchemy.
                    failed = True
                    await migrating.execute(sa.text("ROLLBACK TO SAVEPOINT drop_attempt"))

                assert failed, "the contended lock should not have been granted"

                # The rolled-back attempt must leave llm_usage_events free, which
                # a third session proves by taking it immediately with NOWAIT.
                async with observer.connect() as probe:
                    await probe.execute(sa.text("BEGIN"))
                    await probe.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
                    await probe.execute(sa.text("LOCK TABLE llm_usage_events IN ACCESS EXCLUSIVE MODE NOWAIT"))
                    await probe.execute(sa.text("ROLLBACK"))

                await migrating.execute(sa.text("ROLLBACK"))
            await blocking.execute(sa.text("ROLLBACK"))
    finally:
        for bound in (engine, contender, observer):
            await bound.dispose()
