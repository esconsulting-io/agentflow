"""Real PostgreSQL proof for balance and rollup reporting reads."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.budget.context import BudgetContext, BudgetLineageRef, BudgetSubject
from framework.budget.grant_repository import provision_budget_counters_in_session
from framework.budget.identity import (
    canonical_budget_subject_key,
    canonical_budget_subject_key_for,
    canonical_reporting_lineage_key,
)
from framework.budget.policy import BudgetPolicyDocument
from framework.budget.policy_store import budget_policy_digest
from framework.budget.reporting import (
    load_budget_counter_status_in_session,
    load_budget_lineage_rollups_in_session,
    load_budget_rollups_in_session,
)
from framework.budget.resolution import BudgetAttemptDimensions, resolve_budget_counters
from framework.budget.rollups import SettledUsageEvent, apply_usage_rollups_in_session
from framework.extensions.budget_context import BudgetReportingEntitlement

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _database_url() -> str:
    value = os.getenv("BUDGET_TEST_DATABASE_URL")
    if not value:
        pytest.skip("BUDGET_TEST_DATABASE_URL is required")
    return value.replace("postgresql://", "postgresql+asyncpg://", 1)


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
                        total_cost_usd=Decimal("3"),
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
                        total_cost_usd=Decimal("7"),
                        input_tokens=20,
                        output_tokens=8,
                        cached_tokens=0,
                        cache_write_tokens=0,
                        reasoning_tokens=0,
                    ),
                ),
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
        assert breakdown[0].dimensions == (("model", "gpt-test"),)
        assert breakdown[0].total_cost_usd == Decimal("10.00000000")
        hq_row = next(row for row in lineage if row.subject_id == hq.subject_id)
        assert hq_row.direct_cost_usd == Decimal("3.00000000")
        assert hq_row.descendant_cost_usd == Decimal("7.00000000")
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
