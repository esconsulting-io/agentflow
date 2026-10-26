"""Real PostgreSQL proof for balance and rollup reporting reads."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.billing.usage_adjustments import LlmUsageAdjustment, insert_llm_usage_adjustment_in_session
from framework.budget.activation import backfill_legacy_budget_usage_in_session
from framework.budget.context import BudgetContext, BudgetLineageRef, BudgetSubject
from framework.budget.grant_repository import provision_budget_counters_in_session
from framework.budget.identity import (
    canonical_budget_subject_key,
    canonical_budget_subject_key_for,
    canonical_reporting_lineage_key,
)
from framework.budget.policy import BudgetPolicyDocument
from framework.budget.policy_store import budget_policy_digest
from framework.budget.providers import tenant_budget_context
from framework.budget.reporting import (
    load_budget_counter_status_in_session,
    load_budget_lineage_rollups_in_session,
    load_budget_rollups_in_session,
)
from framework.budget.resolution import BudgetAttemptDimensions, resolve_budget_counters
from framework.budget.rollups import (
    SettledUsageEvent,
    UsageRollupCursor,
    apply_usage_rollups_in_session,
    load_settled_usage_events_in_session,
)
from framework.extensions.budget_context import BudgetReportingEntitlement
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


async def test_initial_budget_counter_seed_includes_prior_usage_adjustments() -> None:
    engine = create_async_engine(_database_url())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    tenant_name = f"adjusted-seed-{suffix}"
    usage_event_key = f"adjusted-seed-event-{suffix}"
    now = datetime.now(timezone.utc)
    context = tenant_budget_context(tenant_name)
    policy = BudgetPolicyDocument(monthly_cap_usd="100")
    policy_digest = budget_policy_digest(policy)
    specs = resolve_budget_counters(
        budget_context=context,
        policy=policy,
        reservation_usd=Decimal("1"),
        attempt_dimensions=BudgetAttemptDimensions(),
    )
    usage_params = canonical_usage_params(
        tenant_name=tenant_name,
        created_at=now,
        total_cost_usd=Decimal("5"),
    )

    try:
        async with sessions() as session:
            event_id = await session.scalar(
                sa.text(
                    f"""
                    INSERT INTO llm_usage_events (
                        created_at, tenant_name, principal_type, provider, model_name,
                        input_cost_usd, total_cost_usd, pricing_version, success, usage_event_key,
                        requested_model_name, resolved_model_name, served_model_name,
                        operation_name, {CANONICAL_USAGE_COLUMNS_SQL}
                    ) VALUES (
                        :created_at, :tenant_name, 'system', 'openai', 'openai/gpt-5.4-mini',
                        :total_cost_usd, :total_cost_usd, 'test-v1', true, :usage_event_key,
                        'openai/gpt-5.4-mini', 'openai/gpt-5.4-mini', 'openai/gpt-5.4-mini',
                        'chat_completion', {CANONICAL_USAGE_VALUES_SQL}
                    )
                    RETURNING id
                    """
                ),
                {
                    "created_at": now,
                    "tenant_name": tenant_name,
                    "total_cost_usd": Decimal("5"),
                    "usage_event_key": usage_event_key,
                    **usage_params,
                },
            )
            assert event_id is not None
            await insert_llm_usage_adjustment_in_session(
                session,
                LlmUsageAdjustment(
                    adjustment_key=f"adjusted-seed-credit-{suffix}",
                    usage_event_id=str(event_id),
                    amount_usd=Decimal("-2"),
                    actor_id="integration-test",
                    reason="Provider credit before counter provisioning",
                    created_at=now,
                ),
            )
            provisioned = await provision_budget_counters_in_session(
                session,
                period_start=now.date().replace(day=1),
                budget_context=context,
                counter_specs=specs,
                policy_id=f"adjusted-seed-policy-{suffix}",
                policy_version=1,
                policy_digest=policy_digest,
            )
            committed_cost = await session.scalar(
                sa.text(
                    "SELECT committed_cost_usd FROM budget_monthly_balances "
                    "WHERE period_start = :period_start AND counter_key = :counter_key"
                ),
                {
                    "period_start": now.date().replace(day=1),
                    "counter_key": provisioned[0].counter_key,
                },
            )
            assert Decimal(committed_cost) == Decimal("3")
            await session.rollback()
    finally:
        await engine.dispose()


async def test_reporting_reads_balances_and_classifies_hq_direct_spend() -> None:
    engine = create_async_engine(_database_url())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    now = datetime.now(timezone.utc)
    period_start = now.date().replace(day=1)
    before = now.date() + timedelta(days=1)
    provider = f"report-{suffix}"
    pool = BudgetSubject(provider=provider, subjectType="hq_pool", subjectId=f"hq-{suffix}")
    hq = BudgetSubject(provider=provider, subjectType="account", subjectId=f"hq-{suffix}")
    child = BudgetSubject(provider=provider, subjectType="account", subjectId=f"child-{suffix}")
    product = BudgetLineageRef(provider=provider, subjectType="product", subjectId=f"product-{suffix}")
    hq_lineage = BudgetLineageRef.model_validate(hq.model_dump(by_alias=True))
    child_lineage = BudgetLineageRef.model_validate(child.model_dump(by_alias=True))
    direct_context = BudgetContext(
        provider=provider,
        primarySubject=pool,
        attributionSubject=hq,
        reportingLineage=(product, hq_lineage),
    )
    child_context = BudgetContext(
        provider=provider,
        primarySubject=pool,
        attributionSubject=child,
        reportingLineage=(product, hq_lineage, child_lineage),
    )
    policy = BudgetPolicyDocument(monthly_cap_usd="100")
    policy_digest = budget_policy_digest(policy)
    contexts = (direct_context, child_context)
    direct_cost = Decimal("3.0000000042")
    child_cost = Decimal("7.0000000051")

    try:
        async with sessions() as session:
            for context in contexts:
                specs = resolve_budget_counters(
                    budget_context=context,
                    policy=policy,
                    reservation_usd=Decimal("1"),
                    attempt_dimensions=BudgetAttemptDimensions(),
                )
                await provision_budget_counters_in_session(
                    session,
                    period_start=period_start,
                    budget_context=context,
                    counter_specs=specs,
                    policy_id="report-test",
                    policy_version=1,
                    policy_digest=policy_digest,
                )
            direct_subject_key = canonical_budget_subject_key(direct_context)
            direct_attribution_key = canonical_budget_subject_key_for(hq, context_provider=provider)
            child_attribution_key = canonical_budget_subject_key_for(child, context_provider=provider)
            await apply_usage_rollups_in_session(
                session,
                events=(
                    SettledUsageEvent(
                        event_id=uuid.uuid4(),
                        usage_event_key=f"direct-{suffix}",
                        created_at=now,
                        subject_key=direct_subject_key,
                        attribution_subject_key=direct_attribution_key,
                        budget_context_snapshot=direct_context.model_dump(mode="json", by_alias=True),
                        provider="openai",
                        served_model_name="gpt-test",
                        operation_name="chat",
                        service_tier=None,
                        agent_id=None,
                        total_cost_usd=direct_cost,
                        input_tokens=10,
                        output_tokens=5,
                        cached_tokens=0,
                        cache_write_tokens=0,
                        reasoning_tokens=0,
                    ),
                    SettledUsageEvent(
                        event_id=uuid.uuid4(),
                        usage_event_key=f"child-{suffix}",
                        created_at=now,
                        subject_key=direct_subject_key,
                        attribution_subject_key=child_attribution_key,
                        budget_context_snapshot=child_context.model_dump(mode="json", by_alias=True),
                        provider="openai",
                        served_model_name="gpt-test",
                        operation_name="chat",
                        service_tier=None,
                        agent_id=None,
                        total_cost_usd=child_cost,
                        input_tokens=20,
                        output_tokens=8,
                        cached_tokens=0,
                        cache_write_tokens=0,
                        reasoning_tokens=0,
                    ),
                ),
            )
            await session.execute(
                sa.text(
                    """
                    UPDATE budget_monthly_balances
                    SET committed_cost_usd = :committed_cost_usd
                    WHERE period_start = :period_start AND subject_key = :subject_key
                    """
                ),
                {
                    "committed_cost_usd": direct_cost + child_cost,
                    "period_start": period_start,
                    "subject_key": direct_subject_key,
                },
            )
            await session.commit()

        entitlement = BudgetReportingEntitlement.for_attribution_subjects((hq, child), required_lineage_subject=hq)
        async with sessions() as session:
            statuses = await load_budget_counter_status_in_session(
                session,
                period_start=period_start,
                budget_context=direct_context,
            )
            breakdown = await load_budget_rollups_in_session(
                session,
                since=period_start,
                before=before,
                schemas=("model",),
                entitlement=entitlement,
                budget_context=direct_context,
            )
            lineage = await load_budget_lineage_rollups_in_session(
                session,
                since=period_start,
                before=before,
                entitlement=entitlement,
                budget_context=direct_context,
            )

        assert len(statuses) == 1
        assert statuses[0].monthly_cap_usd == Decimal("100.00000000")
        assert statuses[0].committed_cost_usd == direct_cost + child_cost
        assert breakdown[0].dimensions == (("model", "gpt-test"),)
        assert breakdown[0].total_cost_usd == direct_cost + child_cost
        hq_row = next(row for row in lineage if row.subject_id == hq.subject_id)
        assert hq_row.direct_cost_usd == direct_cost
        assert hq_row.descendant_cost_usd == child_cost
    finally:
        async with sessions() as session:
            await session.execute(
                sa.text("DELETE FROM usage_daily_rollups WHERE lineage_key = ANY(:keys)"),
                {"keys": [canonical_reporting_lineage_key(context) for context in contexts]},
            )
            await session.execute(
                sa.text(
                    "DELETE FROM budget_monthly_balances WHERE period_start = :period_start "
                    "AND subject_key = :subject_key"
                ),
                {"period_start": period_start, "subject_key": canonical_budget_subject_key(direct_context)},
            )
            await session.commit()
        await engine.dispose()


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
