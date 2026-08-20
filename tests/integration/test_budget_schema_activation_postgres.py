"""Real PostgreSQL proof for bounded legacy activation and writer fencing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.budget.activation import (
    advance_budget_schema_activation_in_session,
    backfill_legacy_budget_usage_in_session,
    drive_legacy_budget_backfill,
)
from framework.budget.context import BudgetContext
from framework.budget.grant_repository import provision_budget_counters_in_session
from framework.budget.policy_store import get_active_budget_policy_in_session
from framework.budget.resolution import BudgetAttemptDimensions, resolve_budget_counters

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _database_url() -> str:
    value = os.getenv("BUDGET_TEST_DATABASE_URL")
    if not value:
        pytest.skip("BUDGET_TEST_DATABASE_URL is required")
    return value.replace("postgresql://", "postgresql+asyncpg://", 1)


async def test_legacy_usage_activates_truthfully_and_fences_old_writers() -> None:
    engine = create_async_engine(_database_url())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    tenant_name = f"legacy-{suffix}"
    event_id = uuid.uuid4()
    created_at = datetime.now(timezone.utc)
    prior_state: dict | None = None
    try:
        async with sessions() as session, session.begin():
            # Activation is a one-way transition recorded on a singleton row, and
            # this database is shared with every other integration test. Capture
            # the prior row so the transition can be undone: left activated, the
            # writer fence rejects every later legacy usage insert and the whole
            # shard fails on a state this one test changed.
            prior_state = (
                (
                    await session.execute(
                        sa.text(
                            """
                            SELECT state, activated_at, source_cursor,
                                   reconciliation_digest
                            FROM budget_schema_state WHERE singleton_id = 1
                            """
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            await session.execute(
                sa.text(
                    """
                    UPDATE budget_schema_state
                    SET state = 'capture_ready', activated_at = NULL,
                        source_cursor = NULL, reconciliation_digest = NULL
                    WHERE singleton_id = 1
                    """
                )
            )
            await session.execute(
                sa.text(
                    """
                    INSERT INTO llm_usage_events (
                        id, created_at, tenant_name, user_id, principal_type,
                        provider, model_name, input_tokens, output_tokens,
                        total_cost_usd, pricing_version, success, metadata,
                        pricing_basis
                    ) VALUES (
                        :id, :created_at, :tenant_name, :user_id, 'human',
                        'openai', 'gpt-test', 10, 5, 3.25, 'legacy-v1', TRUE,
                        '{}'::jsonb, '{}'::jsonb
                    )
                    """
                ),
                {
                    "id": event_id,
                    "created_at": created_at,
                    "tenant_name": tenant_name,
                    "user_id": f"user-{suffix}",
                },
            )

        result = None
        for _index in range(20):
            async with sessions() as session, session.begin():
                result = await advance_budget_schema_activation_in_session(
                    session,
                    batch_size=1000,
                )
            if result.activated:
                break
        assert result is not None and result.activated

        async with sessions() as session, session.begin():
            migrated = (
                (
                    await session.execute(
                        sa.text(
                            """
                        SELECT budget_provider, budget_subject_type,
                               budget_subject_id, budget_subject_key,
                               attribution_subject_key, budget_period_start,
                               budget_operation_id, budget_context_snapshot
                        FROM llm_usage_events WHERE id = :id
                        """
                        ),
                        {"id": event_id},
                    )
                )
                .mappings()
                .one()
            )
            assert migrated["budget_provider"] == "default"
            assert migrated["budget_subject_type"] == "tenant"
            assert migrated["budget_subject_id"] == tenant_name
            assert migrated["budget_subject_key"] == migrated["attribution_subject_key"]
            assert migrated["budget_period_start"] == created_at.date().replace(day=1)
            assert migrated["budget_operation_id"] is None
            assert migrated["budget_context_snapshot"]["primarySubject"]["subjectId"] == tenant_name

            context = BudgetContext.model_validate(migrated["budget_context_snapshot"])
            policy = await get_active_budget_policy_in_session(session, policy_id="default")
            specs = resolve_budget_counters(
                budget_context=context,
                policy=policy.document,
                reservation_usd=Decimal("1"),
                attempt_dimensions=BudgetAttemptDimensions(),
            )
            provisioned = await provision_budget_counters_in_session(
                session,
                period_start=created_at.date().replace(day=1),
                budget_context=context,
                counter_specs=specs,
                policy_id=policy.policy_id,
                policy_version=policy.version,
                policy_digest=policy.digest,
            )
            committed_rows = (
                (
                    await session.execute(
                        sa.text(
                            """
                    SELECT counter_key, committed_cost_usd FROM budget_monthly_balances
                    WHERE period_start = :period_start
                      AND counter_key = ANY(CAST(:counter_keys AS text[]))
                    """
                        ),
                        {
                            "period_start": created_at.date().replace(day=1),
                            "counter_keys": [counter.counter_key for counter in provisioned],
                        },
                    )
                )
                .mappings()
                .all()
            )
            assert len(committed_rows) == len(provisioned)
            assert {Decimal(str(row["committed_cost_usd"])) for row in committed_rows} == {Decimal("3.25000000")}

        async with sessions() as session:
            with pytest.raises(Exception, match="legacy budget write rejected"):
                async with session.begin():
                    await session.execute(
                        sa.text(
                            """
                            INSERT INTO llm_usage_events (
                                tenant_name, principal_type, provider, model_name,
                                total_cost_usd, pricing_version, success, metadata,
                                pricing_basis
                            ) VALUES (
                                :tenant_name, 'system', 'openai', 'gpt-test',
                                1, 'legacy-v1', TRUE, '{}'::jsonb, '{}'::jsonb
                            )
                            """
                        ),
                        {"tenant_name": tenant_name},
                    )
    finally:
        try:
            if prior_state is not None:
                async with sessions() as session, session.begin():
                    await session.execute(
                        sa.text(
                            """
                            UPDATE budget_schema_state
                            SET state = :state, activated_at = :activated_at,
                                source_cursor = :source_cursor,
                                reconciliation_digest = :reconciliation_digest
                            WHERE singleton_id = 1
                            """
                        ),
                        dict(prior_state),
                    )
                    await session.execute(
                        sa.text("DELETE FROM llm_usage_events WHERE id = :id"),
                        {"id": event_id},
                    )
        finally:
            await engine.dispose()


async def test_activation_backfills_usage_older_than_the_seeded_partitions() -> None:
    """Legacy usage predating the migration month must not stall activation.

    0195 seeds only the current and next month and creates no default partition,
    so replaying a historical ``llm_usage_events`` row used to raise
    ``no partition of relation "usage_rollup_events" found for row``.  That rolls
    the batch back, activation never leaves ``backfilling``, and canonical
    admission stays inactive -- which fails every provider call closed.
    """

    engine = create_async_engine(_database_url())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    tenant_name = f"legacy-old-{suffix}"
    event_id = uuid.uuid4()
    # Comfortably outside the migration's current/next-month window, and old
    # enough that no other test's fixtures will have created the partition.
    created_at = datetime(2019, 3, 14, 12, 0, tzinfo=timezone.utc)
    usage_day = created_at.date()
    prior_state: dict | None = None
    try:
        async with sessions() as session, session.begin():
            prior_state = (
                (
                    await session.execute(
                        sa.text(
                            """
                            SELECT state, activated_at, source_cursor,
                                   reconciliation_digest
                            FROM budget_schema_state WHERE singleton_id = 1
                            """
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            await session.execute(
                sa.text(
                    """
                    UPDATE budget_schema_state
                    SET state = 'capture_ready', activated_at = NULL,
                        source_cursor = NULL, reconciliation_digest = NULL
                    WHERE singleton_id = 1
                    """
                )
            )
            await session.execute(
                sa.text(
                    """
                    INSERT INTO llm_usage_events (
                        id, created_at, tenant_name, user_id, principal_type,
                        provider, model_name, input_tokens, output_tokens,
                        total_cost_usd, pricing_version, success, metadata,
                        pricing_basis
                    ) VALUES (
                        :id, :created_at, :tenant_name, :user_id, 'human',
                        'openai', 'gpt-test', 7, 3, 1.50, 'legacy-v1', TRUE,
                        '{}'::jsonb, '{}'::jsonb
                    )
                    """
                ),
                {
                    "id": event_id,
                    "created_at": created_at,
                    "tenant_name": tenant_name,
                    "user_id": f"user-{suffix}",
                },
            )

        result = None
        for _index in range(20):
            async with sessions() as session, session.begin():
                result = await advance_budget_schema_activation_in_session(
                    session,
                    batch_size=1000,
                )
            if result.activated:
                break
        assert result is not None and result.activated

        async with sessions() as session, session.begin():
            rolled_up = (
                (
                    await session.execute(
                        sa.text(
                            """
                            SELECT sum(rollup.total_cost_usd) AS total_cost_usd
                            FROM usage_daily_rollups rollup
                            JOIN budget_subjects subject
                              ON subject.subject_key = rollup.subject_key
                            WHERE rollup.usage_day = :usage_day
                              AND rollup.rollup_schema = 'total'
                              AND subject.subject_id = :tenant_name
                            """
                        ),
                        {"usage_day": usage_day, "tenant_name": tenant_name},
                    )
                )
                .mappings()
                .one()
            )
            assert Decimal(str(rolled_up["total_cost_usd"])) == Decimal("1.50000000")
    finally:
        try:
            if prior_state is not None:
                async with sessions() as session, session.begin():
                    await session.execute(
                        sa.text(
                            """
                            UPDATE budget_schema_state
                            SET state = :state, activated_at = :activated_at,
                                source_cursor = :source_cursor,
                                reconciliation_digest = :reconciliation_digest
                            WHERE singleton_id = 1
                            """
                        ),
                        dict(prior_state),
                    )
                    await session.execute(
                        sa.text("DELETE FROM llm_usage_events WHERE id = :id"),
                        {"id": event_id},
                    )
        finally:
            await engine.dispose()


async def test_deploy_time_backfill_attributes_history_without_cutting_over() -> None:
    """The deploy step runs while the previous release still writes legacy rows.

    Attribution has to happen before the new release serves, or admission is
    fail-closed for the whole backlog. But the cutover installs the fence that
    rejects legacy writes, so it must not run until no legacy writer is left --
    that is the post-deploy scheduled job's decision, not the deploy step's.
    """

    engine = create_async_engine(_database_url())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    tenant_name = f"deploy-{suffix}"
    created_at = datetime(2020, 6, 9, 12, 0, tzinfo=timezone.utc)
    event_ids = [uuid.uuid4() for _ in range(3)]
    prior_state: dict | None = None
    try:
        async with sessions() as session, session.begin():
            prior_state = (
                (
                    await session.execute(
                        sa.text(
                            """
                            SELECT state, activated_at, source_cursor,
                                   reconciliation_digest
                            FROM budget_schema_state WHERE singleton_id = 1
                            """
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            await session.execute(
                sa.text(
                    """
                    UPDATE budget_schema_state
                    SET state = 'capture_ready', activated_at = NULL,
                        source_cursor = NULL, reconciliation_digest = NULL
                    WHERE singleton_id = 1
                    """
                )
            )
            for index, event_id in enumerate(event_ids):
                await session.execute(
                    sa.text(
                        """
                        INSERT INTO llm_usage_events (
                            id, created_at, tenant_name, user_id, principal_type,
                            provider, model_name, input_tokens, output_tokens,
                            total_cost_usd, pricing_version, success, metadata,
                            pricing_basis
                        ) VALUES (
                            :id, :created_at, :tenant_name, :user_id, 'human',
                            'openai', 'gpt-test', 4, 2, 1.00, 'legacy-v1', TRUE,
                            '{}'::jsonb, '{}'::jsonb
                        )
                        """
                    ),
                    {
                        "id": event_id,
                        "created_at": created_at + timedelta(minutes=index),
                        "tenant_name": tenant_name,
                        "user_id": f"user-{suffix}",
                    },
                )

        progress = await drive_legacy_budget_backfill(sessions, batch_size=2)

        assert progress.outcome == "exhausted"
        assert progress.rows_backfilled >= len(event_ids)

        async with sessions() as session, session.begin():
            unattributed = await session.scalar(
                sa.text("SELECT count(*) FROM llm_usage_events WHERE budget_subject_key IS NULL")
            )
            state = await session.scalar(sa.text("SELECT state FROM budget_schema_state WHERE singleton_id = 1"))
        assert int(unattributed or 0) == 0
        # The deploy step attributed everything but left the fence uninstalled.
        assert state != "active"

        # A legacy write from the still-running previous release is accepted.
        straggler = uuid.uuid4()
        event_ids.append(straggler)
        async with sessions() as session, session.begin():
            await session.execute(
                sa.text(
                    """
                    INSERT INTO llm_usage_events (
                        id, created_at, tenant_name, user_id, principal_type,
                        provider, model_name, input_tokens, output_tokens,
                        total_cost_usd, pricing_version, success, metadata,
                        pricing_basis
                    ) VALUES (
                        :id, :created_at, :tenant_name, :user_id, 'human',
                        'openai', 'gpt-test', 4, 2, 1.00, 'legacy-v1', TRUE,
                        '{}'::jsonb, '{}'::jsonb
                    )
                    """
                ),
                {
                    "id": straggler,
                    "created_at": created_at + timedelta(hours=1),
                    "tenant_name": tenant_name,
                    "user_id": f"user-{suffix}",
                },
            )

        # Only once the old release is gone does the scheduled job cut over.
        result = None
        for _index in range(40):
            async with sessions() as session, session.begin():
                result = await advance_budget_schema_activation_in_session(session, batch_size=1000)
            if result.activated:
                break
        assert result is not None and result.activated

        # A second deploy over an activated database is a cheap no-op.
        async with sessions() as session, session.begin():
            settled = await backfill_legacy_budget_usage_in_session(session)
        assert settled.state == "active"
        assert settled.exhausted is True
        assert settled.rows_backfilled == 0
    finally:
        try:
            if prior_state is not None:
                async with sessions() as session, session.begin():
                    await session.execute(
                        sa.text(
                            """
                            UPDATE budget_schema_state
                            SET state = :state, activated_at = :activated_at,
                                source_cursor = :source_cursor,
                                reconciliation_digest = :reconciliation_digest
                            WHERE singleton_id = 1
                            """
                        ),
                        dict(prior_state),
                    )
                    await session.execute(
                        sa.text("DELETE FROM llm_usage_events WHERE id = ANY(CAST(:ids AS uuid[]))"),
                        {"ids": [str(event_id) for event_id in event_ids]},
                    )
        finally:
            await engine.dispose()
