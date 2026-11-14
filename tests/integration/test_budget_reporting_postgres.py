"""Real PostgreSQL proof for rollup reporting reads."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.budget.activation import backfill_legacy_budget_usage_in_session
from framework.budget.context import BudgetContext, BudgetSubject
from framework.budget.identity import (
    canonical_budget_subject_key,
    canonical_reporting_lineage_key,
)
from framework.budget.rollups import (
    UsageRollupCursor,
    apply_usage_rollups_in_session,
    load_settled_usage_events_in_session,
)
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _database_url() -> str:
    value = os.getenv("BUDGET_TEST_DATABASE_URL")
    if not value:
        pytest.skip("BUDGET_TEST_DATABASE_URL is required")
    return value.replace("postgresql://", "postgresql+asyncpg://", 1)


async def test_rollup_source_excludes_legacy_money_from_mixed_migrated_rows() -> None:
    engine = create_async_engine(_database_url())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    tenant_name = f"exact-spend-{suffix}"
    now = datetime.now(timezone.utc)
    context = BudgetContext(
        provider="default",
        primarySubject=BudgetSubject(provider="default", subjectType="tenant", subjectId=tenant_name),
    )
    subject_key = canonical_budget_subject_key(context)
    exact_cost = Decimal("4.500000001")
    legacy_cost = Decimal("999.99")
    insert_sql = sa.text(
        f"""
        INSERT INTO llm_usage_events (
            created_at, tenant_name, user_id, principal_type, provider, model_name,
            input_tokens, output_tokens, input_cost_usd, output_cost_usd,
            total_cost_usd, pricing_version, success, usage_event_key,
            budget_context_snapshot, requested_model_name, resolved_model_name,
            served_model_name, operation_name, {CANONICAL_USAGE_COLUMNS_SQL}
        ) VALUES (
            :created_at, :tenant_name, :user_id, 'human', 'openai', :model_name,
            :input_tokens, :output_tokens, :total_cost_usd, 0,
            :total_cost_usd, 'test-v1', true, :usage_event_key,
            CAST(:budget_context_snapshot AS jsonb), :model_name, :model_name,
            :model_name, 'chat', {CANONICAL_USAGE_VALUES_SQL}
        )
        """
    )

    try:
        async with sessions() as session:
            exact_params = canonical_usage_params(
                tenant_name=tenant_name,
                created_at=now,
                total_cost_usd=exact_cost,
            )
            await session.execute(
                insert_sql,
                {
                    "created_at": now,
                    "tenant_name": tenant_name,
                    "user_id": f"user-{suffix}",
                    "model_name": "gpt-exact",
                    "input_tokens": 11,
                    "output_tokens": 3,
                    "total_cost_usd": exact_cost,
                    "usage_event_key": f"exact-{suffix}",
                    "budget_context_snapshot": context.model_dump_json(by_alias=True),
                    **exact_params,
                },
            )

            constraint_definition = await session.scalar(
                sa.text(
                    """
                    SELECT pg_get_constraintdef(oid)
                    FROM pg_constraint
                    WHERE conrelid = 'llm_usage_events'::regclass
                      AND conname = 'llm_usage_events_execution_charge_envelope_check'
                    """
                )
            )
            assert constraint_definition is not None
            await session.execute(
                sa.text("ALTER TABLE llm_usage_events DROP CONSTRAINT llm_usage_events_execution_charge_envelope_check")
            )
            legacy_params = {
                **canonical_usage_params(
                    tenant_name=tenant_name,
                    created_at=now + timedelta(microseconds=1),
                    total_cost_usd=legacy_cost,
                ),
                "budget_provider": None,
                "budget_subject_type": None,
                "budget_subject_id": None,
                "budget_subject_key": None,
                "attribution_provider": None,
                "attribution_subject_type": None,
                "attribution_subject_id": None,
                "attribution_subject_key": None,
                "budget_period_start": None,
                "accounting_contract_version": None,
                "usage_event_digest": None,
                "billable_line_items": None,
                "charge_source": None,
                "charge_currency": None,
                "charge_digest": None,
                "charge_source_reference": None,
                "installation_id": None,
                "billing_scope_id": None,
                "credential_version_id": None,
                "rate_card_id": None,
            }
            await session.execute(
                insert_sql,
                {
                    "created_at": now + timedelta(microseconds=1),
                    "tenant_name": tenant_name,
                    "user_id": f"user-{suffix}",
                    "model_name": "legacy-model",
                    "input_tokens": 1000,
                    "output_tokens": 500,
                    "total_cost_usd": legacy_cost,
                    "usage_event_key": f"legacy-{suffix}",
                    "budget_context_snapshot": None,
                    **legacy_params,
                },
            )
            await session.execute(
                sa.text("UPDATE budget_schema_state SET state = 'backfilling' WHERE singleton_id = 1")
            )
            backfill = await backfill_legacy_budget_usage_in_session(session, batch_size=1000)
            assert backfill.rows_backfilled >= 1
            legacy_projection_count = await session.scalar(
                sa.text("SELECT count(*) FROM usage_rollup_events WHERE usage_event_key = :usage_event_key"),
                {"usage_event_key": f"legacy-{suffix}"},
            )
            assert legacy_projection_count == 0
            await session.execute(
                sa.text(
                    "ALTER TABLE llm_usage_events ADD CONSTRAINT "
                    "llm_usage_events_execution_charge_envelope_check "
                    f"{constraint_definition}"
                )
            )

            events = await load_settled_usage_events_in_session(
                session,
                after=UsageRollupCursor(created_at=now - timedelta(seconds=1), event_id=uuid.UUID(int=0)),
            )
            matching_events = tuple(event for event in events if event.subject_key == subject_key)
            assert len(matching_events) == 1
            assert matching_events[0].usage_event_key == f"exact-{suffix}"
            assert matching_events[0].total_cost_usd == exact_cost

            await session.execute(
                sa.text(
                    """
                    INSERT INTO budget_subjects (subject_key, provider, subject_type, subject_id)
                    VALUES (:subject_key, 'default', 'tenant', :tenant_name)
                    ON CONFLICT (subject_key) DO NOTHING
                    """
                ),
                {"subject_key": subject_key, "tenant_name": tenant_name},
            )
            await session.execute(
                sa.text(
                    """
                    INSERT INTO budget_reporting_lineages (
                        lineage_key, schema_version, lineage_document
                    ) VALUES (:lineage_key, 1, '[]'::jsonb)
                    ON CONFLICT (lineage_key) DO NOTHING
                    """
                ),
                {"lineage_key": canonical_reporting_lineage_key(context)},
            )

            await apply_usage_rollups_in_session(session, events=matching_events)
            rollup = (
                await session.execute(
                    sa.text(
                        """
                        SELECT total_cost_usd, input_tokens, output_tokens, request_count
                        FROM usage_daily_rollups
                        WHERE subject_key = :subject_key AND rollup_schema = 'total'
                        """
                    ),
                    {"subject_key": subject_key},
                )
            ).one()
            assert Decimal(rollup.total_cost_usd) == exact_cost
            assert rollup.input_tokens == 11
            assert rollup.output_tokens == 3
            assert rollup.request_count == 1
            await session.rollback()
    finally:
        await engine.dispose()
