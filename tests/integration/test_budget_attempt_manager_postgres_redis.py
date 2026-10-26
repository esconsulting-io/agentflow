"""End-to-end local proof for the reusable provider-attempt budget service."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from unittest.mock import AsyncMock
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.billing.attempt_price_snapshot import AttemptPriceRate, AttemptPriceSnapshot
from framework.billing.execution_charges import BillableLineItem, ExecutionCharge
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.llm_usage_writer import LlmUsageEventConflict
from framework.billing.usage_adjustments import (
    LlmUsageAdjustment,
    LlmUsageAdjustmentRejected,
    insert_llm_usage_adjustment_in_session,
)
from framework.budget.attempts import ProviderAttemptBudgetManager
from framework.budget.context import BudgetContext, BudgetSubject
from framework.budget.escrow import (
    BudgetRedisCapacityDenied,
    BudgetRedisNamespace,
    BudgetRedisUnavailable,
    RedisBudgetRecoveryFence,
)
from framework.budget.identity import (
    BudgetPeriod,
    TenantShardIdentity,
    canonical_budget_subject_key,
)
from framework.budget.policy import BudgetPolicyDocument
from framework.budget.policy_store import (
    append_budget_policy_version_in_session,
    ensure_budget_policy_in_session,
)
from framework.budget.recovery import run_budget_redis_recovery
from framework.budget.resolution import BudgetAttemptDimensions
from framework.budget.rollups import (
    project_next_usage_rollup_batch_in_session,
)
from framework.database.connection import tenant_context
from framework.plugins.contracts import ScopeRef
from tests.integration.api.canonical_usage_columns import truncate_exact_usage_events

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
async def budget_tenant_context():
    async with tenant_context("budget-attempt-test"):
        yield


async def test_provider_attempt_service_refreshes_policy_and_epoch_without_restart() -> None:
    database_url = os.getenv("BUDGET_TEST_DATABASE_URL")
    redis_url = os.getenv("BUDGET_TEST_REDIS_URL")
    if not database_url or not redis_url:
        pytest.skip("BUDGET_TEST_DATABASE_URL and BUDGET_TEST_REDIS_URL are required")
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    aioredis = pytest.importorskip("redis.asyncio")
    redis = aioredis.from_url(redis_url, decode_responses=True)
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    unique_id = uuid.uuid4().hex
    tenant_database = f"budget_refresh_{unique_id}"
    policy_id = f"test-policy-{unique_id}"
    shard = TenantShardIdentity.from_tenant_database(
        environment="test",
        tenant_database=tenant_database,
    )
    context = BudgetContext(
        provider="default",
        primarySubject=BudgetSubject(
            provider="default",
            subjectType="tenant",
            subjectId=tenant_database,
        ),
        policyTemplateId=policy_id,
        enabledGuardrailKinds=(),
    )
    now = datetime.now(timezone.utc)
    period = BudgetPeriod.from_instant(now)
    dimensions = BudgetAttemptDimensions(
        resolved_model="openai/gpt-5.4-mini",
        provider="openai",
        operation="chat_completion",
    )
    attempts = []
    namespaces: list[BudgetRedisNamespace] = []
    try:
        async with sessions() as session:
            await ensure_budget_policy_in_session(
                session,
                policy_id=policy_id,
                default_document=BudgetPolicyDocument(
                    monthly_cap_usd="0.10",
                    user_budget_enabled=False,
                ),
            )
            await session.execute(sa.text("UPDATE budget_redis_state SET state = 'active' WHERE singleton_id = 1"))
            redis_epoch = int(
                await session.scalar(sa.text("SELECT redis_epoch FROM budget_redis_state WHERE singleton_id = 1"))
            )
            await session.commit()
        namespace = BudgetRedisNamespace(
            shard=shard,
            period_start=period.period_start,
            primary_subject_key=canonical_budget_subject_key(context),
            redis_epoch=redis_epoch,
        )
        namespaces.append(namespace)
        await RedisBudgetRecoveryFence(redis).publish_epoch(
            namespace,
            expires_at=now + timedelta(days=70),
        )
        manager = ProviderAttemptBudgetManager(
            session_factory=sessions,
            shard=shard,
            redis_client=redis,
        )

        first = await manager.prepare_for_provider(
            event_key=f"test:{uuid.uuid4()}",
            budget_context=context,
            reservation_usd=Decimal("0.01"),
            attempt_dimensions=dimensions,
            pricing_version="test-v1",
            now=now,
        )
        attempts.append(first)
        assert first.policy_version == 1
        await manager._escrow.reconcile(
            namespace=first.namespace,
            operation_id=first.plan.operation_id,
            counters=first.plan.redis_counters,
            return_usd_by_counter={
                counter.spec.counter_key: counter.spec.reservation_usd for counter in first.plan.counters
            },
            ttl_seconds=3600,
        )

        async with sessions() as session:
            await append_budget_policy_version_in_session(
                session,
                policy_id=policy_id,
                expected_lock_version=1,
                document=BudgetPolicyDocument(
                    monthly_cap_usd="10",
                    user_budget_enabled=False,
                ),
                updated_by_user_id="integration-test",
            )
            await session.commit()

        refreshed = await manager.prepare_for_provider(
            event_key=f"test:{uuid.uuid4()}",
            budget_context=context,
            reservation_usd=Decimal("0.01"),
            attempt_dimensions=dimensions,
            pricing_version="test-v1",
            now=now,
        )
        attempts.append(refreshed)
        assert refreshed.policy_version == 2
        assert {counter.spec.monthly_cap_usd for counter in refreshed.plan.counters} == {Decimal("10.00000000")}
        await manager._escrow.reconcile(
            namespace=refreshed.namespace,
            operation_id=refreshed.plan.operation_id,
            counters=refreshed.plan.redis_counters,
            return_usd_by_counter={
                counter.spec.counter_key: counter.spec.reservation_usd for counter in refreshed.plan.counters
            },
            ttl_seconds=3600,
        )

        recovery = await run_budget_redis_recovery(
            session_factory=sessions,
            redis_client=redis,
            shard=shard,
        )
        assert recovery.activated is True
        assert recovery.progress.redis_epoch > refreshed.plan.redis_epoch

        rotated = await manager.prepare_for_provider(
            event_key=f"test:{uuid.uuid4()}",
            budget_context=context,
            reservation_usd=Decimal("0.01"),
            attempt_dimensions=dimensions,
            pricing_version="test-v1",
            now=now,
        )
        attempts.append(rotated)
        assert rotated.plan.redis_epoch == recovery.progress.redis_epoch
        await manager._escrow.reconcile(
            namespace=rotated.namespace,
            operation_id=rotated.plan.operation_id,
            counters=rotated.plan.redis_counters,
            return_usd_by_counter={
                counter.spec.counter_key: counter.spec.reservation_usd for counter in rotated.plan.counters
            },
            ttl_seconds=3600,
        )
    finally:
        for namespace in namespaces:
            keys = [key async for key in redis.scan_iter(match=f"agentflow:budget:{namespace.hash_tag}:*")]
            if keys:
                await redis.delete(*keys)
        await redis.aclose()
        async with sessions() as session:
            operation_ids = [attempt.plan.operation_id for attempt in attempts]
            if operation_ids:
                await session.execute(
                    sa.text("DELETE FROM budget_counter_events WHERE operation_id = ANY(:ids)"),
                    {"ids": operation_ids},
                )
                await session.execute(
                    sa.text("DELETE FROM budget_operation_counters WHERE operation_id = ANY(:ids)"),
                    {"ids": operation_ids},
                )
                await session.execute(
                    sa.text("DELETE FROM budget_operations WHERE operation_id = ANY(:ids)"),
                    {"ids": operation_ids},
                )
            await session.execute(
                sa.text(
                    "DELETE FROM budget_capacity_grants WHERE counter_key IN "
                    "(SELECT counter_key FROM budget_monthly_balances WHERE subject_key = :subject_key)"
                ),
                {"subject_key": canonical_budget_subject_key(context)},
            )
            await session.execute(
                sa.text("DELETE FROM budget_monthly_balances WHERE subject_key = :subject_key"),
                {"subject_key": canonical_budget_subject_key(context)},
            )
            await session.execute(
                sa.text("DELETE FROM budget_policy_active WHERE policy_id = :policy_id"),
                {"policy_id": policy_id},
            )
            await session.execute(
                sa.text("DELETE FROM budget_policy_versions WHERE policy_id = :policy_id"),
                {"policy_id": policy_id},
            )
            await session.commit()
        await engine.dispose()


async def test_provider_attempt_service_prepares_starts_and_settles(monkeypatch) -> None:
    database_url = os.getenv("BUDGET_TEST_DATABASE_URL")
    redis_url = os.getenv("BUDGET_TEST_REDIS_URL")
    if not database_url or not redis_url:
        pytest.skip("BUDGET_TEST_DATABASE_URL and BUDGET_TEST_REDIS_URL are required")
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    aioredis = pytest.importorskip("redis.asyncio")
    redis = aioredis.from_url(redis_url, decode_responses=True)
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    tenant_database = f"budget_{uuid.uuid4().hex}"
    shard = TenantShardIdentity.from_tenant_database(
        environment="test",
        tenant_database=tenant_database,
    )
    budget_scope = ScopeRef(
        provider="default",
        scope_type="account",
        scope_id=tenant_database,
    )
    context = BudgetContext(
        provider="default",
        primarySubject=BudgetSubject(
            provider="default",
            subjectType="tenant",
            subjectId=tenant_database,
        ),
        overridePath=(budget_scope,),
        allowanceOverrideScope=budget_scope,
        allowanceOverrideUsd="10",
        allowanceSourceVersion="integration-test-v1",
        enabledGuardrailKinds=(),
    )
    now = datetime.now(timezone.utc)
    period = BudgetPeriod.from_instant(now)
    exact_cost = Decimal("0.2500000042")
    attempts = []
    namespace: BudgetRedisNamespace | None = None
    try:
        async with sessions() as session:
            await session.execute(sa.text("UPDATE budget_redis_state SET state = 'active' WHERE singleton_id = 1"))
            active_redis_epoch = int(
                await session.scalar(sa.text("SELECT redis_epoch FROM budget_redis_state WHERE singleton_id = 1"))
            )
            await session.commit()
        namespace = BudgetRedisNamespace(
            shard=shard,
            period_start=period.period_start,
            primary_subject_key=canonical_budget_subject_key(context),
            redis_epoch=active_redis_epoch,
        )
        await RedisBudgetRecoveryFence(redis).publish_epoch(
            namespace,
            expires_at=now + timedelta(days=70),
        )
        manager = ProviderAttemptBudgetManager(
            session_factory=sessions,
            shard=shard,
            redis_client=redis,
        )
        attempt = await manager.prepare(
            event_key=f"test:{uuid.uuid4()}",
            budget_context=context,
            reservation_usd=Decimal("1"),
            attempt_dimensions=BudgetAttemptDimensions(
                resolved_model="openai/gpt-5.4-mini",
                provider="openai",
                operation="chat_completion",
            ),
            pricing_version="test-v1",
            now=now,
        )
        attempts.append(attempt)
        await manager.mark_provider_started(attempt)
        snapshot = AttemptPriceSnapshot(
            provider="openai",
            model_name="openai/gpt-5.4-mini",
            operation="chat_completion",
            currency="USD",
            pricing_source="repository-catalog",
            source_reference="rate-card-test-v1",
            source_version="test-v1",
            source_effective_at=now,
            source_digest="a" * 64,
            request_dimensions={"service_tier": "standard"},
            rates=(
                AttemptPriceRate(
                    meter="provider_request_total",
                    unit="request",
                    unit_size=Decimal("1"),
                    unit_price=exact_cost,
                    rate_entry_id="rate-provider-total",
                    dimensions={"service_tier": "standard"},
                ),
            ),
            conservative=False,
            ceiling_usd=Decimal("1"),
        )
        usage_event = LlmUsageOutboxPayload(
            usage_event_key=attempt.plan.event_key,
            created_at=now,
            tenant_name=tenant_database,
            user_id=None,
            principal_type="system",
            agent_id=None,
            agent_name=None,
            conversation_id=None,
            call_id=None,
            provider="openai",
            model_name="openai/gpt-5.4-mini",
            input_tokens=10,
            output_tokens=10,
            cached_tokens=0,
            cache_write_tokens=0,
            reasoning_tokens=0,
            # Provider receipts settle only the authoritative total; component
            # allocations would be invented rather than provider evidence.
            input_cost_usd=0,
            output_cost_usd=0,
            cached_cost_usd=0,
            cache_write_cost_usd=0,
            total_cost_usd=exact_cost,
            pricing_version="test-v1",
            pricing_basis={},
            duration_ms=1,
            success=True,
            error_type=None,
            metadata={},
            execution_charge=ExecutionCharge(
                source="provider_receipt",
                lines=(
                    BillableLineItem(
                        meter="provider_request_total",
                        quantity=Decimal("1"),
                        unit="request",
                        unit_size=Decimal("1"),
                        unit_price=exact_cost,
                        amount=exact_cost,
                    ),
                ),
                total=exact_cost,
                source_reference="receipt-1",
            ),
            installation_id="installation-test",
            billing_scope_id="scope-openai-platform",
            credential_version_id="credential-v1",
            rate_card_id=None,
            price_snapshot=snapshot,
        )
        outcome = await manager.settle(attempt, usage_event=usage_event)
        duplicate = await manager.settle(attempt, usage_event=usage_event)
        async with sessions() as session:
            usage_event_id = str(
                await session.scalar(
                    sa.text("SELECT id FROM llm_usage_events WHERE usage_event_key = :key"),
                    {"key": usage_event.usage_event_key},
                )
            )
            with pytest.raises(
                LlmUsageAdjustmentRejected,
                match="llm_usage_adjustments_budget_counter_unsupported",
            ):
                await insert_llm_usage_adjustment_in_session(
                    session,
                    LlmUsageAdjustment(
                        adjustment_key=f"budgeted-credit:{uuid.uuid4()}",
                        usage_event_id=usage_event_id,
                        amount_usd=Decimal("-0.01"),
                        actor_id="integration-test",
                        reason="Budget counters do not yet support signed corrections",
                        created_at=now,
                    ),
                )
            await session.rollback()
        conflicting_charge = ExecutionCharge(
            source="rate_card",
            lines=(
                BillableLineItem(
                    meter="input_tokens",
                    quantity=Decimal("1"),
                    unit="token",
                    unit_size=Decimal("1"),
                    unit_price=Decimal("0.1"),
                    amount=Decimal("0.1"),
                ),
                BillableLineItem(
                    meter="output_tokens",
                    quantity=Decimal("1"),
                    unit="token",
                    unit_size=Decimal("1"),
                    unit_price=Decimal("0.1500000042"),
                    amount=Decimal("0.1500000042"),
                ),
            ),
            total=exact_cost,
            source_reference="rate-card-2",
        )
        with pytest.raises(LlmUsageEventConflict, match="already bound"):
            await manager.settle(
                attempt,
                usage_event=replace(
                    usage_event,
                    execution_charge=conflicting_charge,
                    input_cost_usd=Decimal("0.1"),
                    output_cost_usd=Decimal("0.1500000042"),
                    rate_card_id="rate-card-2",
                    price_snapshot=None,
                ),
            )
        with pytest.raises(LlmUsageEventConflict, match="already bound"):
            await manager.settle(
                attempt,
                usage_event=replace(usage_event, credential_version_id="credential-v2"),
            )
        with pytest.raises(LlmUsageEventConflict, match="already bound"):
            await manager.settle(
                attempt,
                usage_event=replace(usage_event, input_tokens=99),
            )

        async with sessions() as session:
            row = (
                await session.execute(
                    sa.text(
                        """
                        SELECT operation.state, operation.outcome_certainty,
                               operation.provider_started_at, operation.actual_cost_usd,
                               allocation.actual_cost_usd AS allocation_actual_cost_usd,
                               event.actual_cost_usd AS event_actual_cost_usd,
                               usage.total_cost_usd AS usage_total_cost_usd,
                               usage.price_snapshot, usage.price_snapshot_digest,
                               balance.monthly_cap_usd,
                               usage.budget_operation_id, usage.budget_subject_key
                        FROM budget_operations operation
                        JOIN llm_usage_events usage
                          ON usage.budget_period_start = operation.period_start
                         AND usage.budget_operation_id = operation.operation_id
                        JOIN budget_operation_counters allocation
                          ON allocation.period_start = operation.period_start
                         AND allocation.operation_id = operation.operation_id
                        JOIN budget_monthly_balances balance
                          ON balance.period_start = allocation.period_start
                         AND balance.counter_key = allocation.counter_key
                        JOIN budget_counter_events event
                          ON event.period_start = operation.period_start
                         AND event.operation_id = operation.operation_id
                         AND event.counter_key = allocation.counter_key
                         AND event.event_kind = 'settled'
                        WHERE operation.period_start = :period
                          AND operation.operation_id = :operation_id
                        """
                    ),
                    {"period": period.period_start, "operation_id": attempt.plan.operation_id},
                )
            ).one()
        assert row.state == "settled"
        assert row.outcome_certainty == "billable"
        assert row.provider_started_at is not None
        assert Decimal(row.actual_cost_usd) == exact_cost
        assert Decimal(row.allocation_actual_cost_usd) == exact_cost
        assert Decimal(row.event_actual_cost_usd) == exact_cost
        assert Decimal(row.usage_total_cost_usd) == exact_cost
        assert row.price_snapshot == snapshot.to_payload()
        assert row.price_snapshot_digest == snapshot.digest
        assert Decimal(row.monthly_cap_usd) == Decimal("10.00000000")
        assert row.budget_operation_id == attempt.plan.operation_id
        assert row.budget_subject_key == attempt.plan.subject_key
        assert outcome.usage_inserted is True
        assert outcome.redis_reconciled is True
        assert duplicate.usage_inserted is False
        assert duplicate.redis_reconciled is True

        async with sessions() as session:
            projected = await project_next_usage_rollup_batch_in_session(session)
            assert projected.scanned_events == 1
            assert projected.applied_projections == 4
            assert (await project_next_usage_rollup_batch_in_session(session)).scanned_events == 0
            total_rollup = (
                await session.execute(
                    sa.text(
                        """
                        SELECT total_cost_usd, request_count, source_event_count
                        FROM usage_daily_rollups
                        WHERE subject_key = :subject_key AND rollup_schema = 'total'
                        """
                    ),
                    {"subject_key": attempt.plan.subject_key},
                )
            ).one()
            assert Decimal(total_rollup.total_cost_usd) == exact_cost
            assert total_rollup.request_count == 1
        assert total_rollup.source_event_count == 1
        await session.commit()

        uncharged_failure_attempt = await manager.prepare(
            event_key=f"test:{uuid.uuid4()}",
            budget_context=context,
            reservation_usd=Decimal("1"),
            attempt_dimensions=BudgetAttemptDimensions(
                resolved_model="openai/gpt-5.4-mini",
                provider="openai",
                operation="chat_completion",
            ),
            pricing_version="test-v1",
            now=now,
        )
        attempts.append(uncharged_failure_attempt)
        await manager.mark_provider_started(uncharged_failure_attempt)
        uncharged_failure_usage = replace(
            usage_event,
            usage_event_key=uncharged_failure_attempt.plan.event_key,
            input_cost_usd=Decimal("0"),
            output_cost_usd=Decimal("0"),
            total_cost_usd=Decimal("0"),
            success=False,
            error_type="ProviderError",
            execution_charge=None,
            installation_id=None,
            billing_scope_id=None,
            credential_version_id=None,
            rate_card_id=None,
        )
        failure_outcome = await manager.settle(
            uncharged_failure_attempt,
            usage_event=uncharged_failure_usage,
        )
        failure_duplicate = await manager.settle(
            uncharged_failure_attempt,
            usage_event=uncharged_failure_usage,
        )
        assert failure_outcome.usage_inserted is True
        assert failure_duplicate.usage_inserted is False

        aborted_attempt = await manager.prepare(
            event_key=f"test:{uuid.uuid4()}",
            budget_context=context,
            reservation_usd=Decimal("1"),
            attempt_dimensions=BudgetAttemptDimensions(
                resolved_model="openai/gpt-5.4-mini",
                provider="openai",
                operation="chat_completion",
            ),
            pricing_version="test-v1",
            now=now,
        )
        attempts.append(aborted_attempt)
        await manager.abort_before_provider(aborted_attempt)
        async with sessions() as session:
            aborted_count = int(
                await session.scalar(
                    sa.text(
                        "SELECT count(*) FROM budget_operations "
                        "WHERE period_start = :period AND operation_id = :operation_id"
                    ),
                    {
                        "period": period.period_start,
                        "operation_id": aborted_attempt.plan.operation_id,
                    },
                )
            )
        assert aborted_count == 0

        recovery_attempt = await manager.prepare(
            event_key=f"test:{uuid.uuid4()}",
            budget_context=context,
            reservation_usd=Decimal("1"),
            attempt_dimensions=BudgetAttemptDimensions(
                resolved_model="openai/gpt-5.4-mini",
                provider="openai",
                operation="chat_completion",
            ),
            pricing_version="test-v1",
            now=now,
        )
        attempts.append(recovery_attempt)
        await manager.mark_provider_started(recovery_attempt)
        recovery_usage = LlmUsageOutboxPayload.decode(
            {
                **usage_event.to_payload(),
                "usage_event_key": recovery_attempt.plan.event_key,
                "usage_event_digest": None,
            }
        )
        monkeypatch.setattr(
            manager._escrow,
            "reconcile",
            AsyncMock(side_effect=BudgetRedisUnavailable("injected outage")),
        )
        recovery_outcome = await manager.settle(
            recovery_attempt,
            usage_event=recovery_usage,
        )
        async with sessions() as session:
            recovery_row = (
                await session.execute(
                    sa.text(
                        """
                        SELECT operation.state, usage.budget_operation_id,
                               bool_or(event.redis_capacity_returned) AS any_returned
                        FROM budget_operations operation
                        JOIN llm_usage_events usage
                          ON usage.budget_period_start = operation.period_start
                         AND usage.budget_operation_id = operation.operation_id
                        JOIN budget_counter_events event
                          ON event.period_start = operation.period_start
                         AND event.operation_id = operation.operation_id
                         AND event.event_kind = 'settled'
                        WHERE operation.period_start = :period
                          AND operation.operation_id = :operation_id
                        GROUP BY operation.state, usage.budget_operation_id
                        """
                    ),
                    {
                        "period": period.period_start,
                        "operation_id": recovery_attempt.plan.operation_id,
                    },
                )
            ).one()
        assert recovery_outcome.usage_inserted is True
        assert recovery_outcome.redis_reconciled is False
        assert recovery_row.state == "settled"
        assert recovery_row.budget_operation_id == recovery_attempt.plan.operation_id
        assert recovery_row.any_returned is False

        monkeypatch.undo()
        breach_attempt = await manager.prepare(
            event_key=f"test:{uuid.uuid4()}",
            budget_context=context,
            reservation_usd=Decimal("1"),
            attempt_dimensions=BudgetAttemptDimensions(
                resolved_model="openai/gpt-5.4-mini",
                provider="openai",
                operation="chat_completion",
            ),
            pricing_version="test-v1",
            now=now,
        )
        attempts.append(breach_attempt)
        await manager.mark_provider_started(breach_attempt)
        breach_usage = replace(
            usage_event,
            usage_event_key=breach_attempt.plan.event_key,
            total_cost_usd=Decimal("2"),
            execution_charge=ExecutionCharge(
                source="provider_receipt",
                lines=(
                    BillableLineItem(
                        meter="provider_request_total",
                        quantity=Decimal("1"),
                        unit="request",
                        unit_size=Decimal("1"),
                        unit_price=Decimal("2"),
                        amount=Decimal("2"),
                    ),
                ),
                total=Decimal("2"),
                source_reference="receipt-breach",
            ),
        )
        breach_outcome = await manager.settle(breach_attempt, usage_event=breach_usage)
        assert breach_outcome.redis_reconciled
        async with sessions() as session:
            assert await session.scalar(
                sa.text(
                    """
                    SELECT bool_and(over_limit)
                    FROM budget_monthly_balances
                    WHERE period_start = :period AND counter_key = ANY(:counter_keys)
                    """
                ),
                {
                    "period": period.period_start,
                    "counter_keys": [counter.spec.counter_key for counter in breach_attempt.plan.counters],
                },
            )
        with pytest.raises(BudgetRedisCapacityDenied):
            await manager._escrow.reserve(
                namespace=breach_attempt.namespace,
                operation_id=uuid.uuid4(),
                counters=breach_attempt.plan.redis_counters,
                ttl_seconds=60,
            )
    finally:
        keys = (
            [key async for key in redis.scan_iter(match=f"agentflow:budget:{namespace.hash_tag}:*")]
            if namespace is not None
            else []
        )
        if keys:
            await redis.delete(*keys)
        await redis.aclose()
        async with sessions() as session:
            if attempts:
                operation_ids = [attempt.plan.operation_id for attempt in attempts]
                usage_event_keys = [attempt.plan.event_key for attempt in attempts]
                await session.execute(
                    sa.text("DELETE FROM usage_rollup_events WHERE usage_event_key = ANY(:event_keys)"),
                    {"event_keys": usage_event_keys},
                )
                await session.execute(
                    sa.text("DELETE FROM usage_daily_rollups WHERE subject_key = :subject_key"),
                    {"subject_key": canonical_budget_subject_key(context)},
                )
                await session.execute(
                    sa.text("DELETE FROM budget_counter_events WHERE operation_id = ANY(:operation_ids)"),
                    {"operation_ids": operation_ids},
                )
                await truncate_exact_usage_events(session)
                await session.execute(
                    sa.text("DELETE FROM budget_operation_counters WHERE operation_id = ANY(:operation_ids)"),
                    {"operation_ids": operation_ids},
                )
                await session.execute(
                    sa.text("DELETE FROM budget_operations WHERE operation_id = ANY(:operation_ids)"),
                    {"operation_ids": operation_ids},
                )
                counter_keys = list(
                    {counter.spec.counter_key for attempt in attempts for counter in attempt.plan.counters}
                )
                await session.execute(
                    sa.text("DELETE FROM budget_capacity_grants WHERE counter_key = ANY(:keys)"),
                    {"keys": counter_keys},
                )
                await session.execute(
                    sa.text("DELETE FROM budget_monthly_balances WHERE subject_key = :subject_key"),
                    {"subject_key": canonical_budget_subject_key(context)},
                )
            await session.execute(
                sa.text("DELETE FROM budget_projection_cursors WHERE projection_name = 'usage_daily_rollups'")
            )
            await session.commit()
        await engine.dispose()
