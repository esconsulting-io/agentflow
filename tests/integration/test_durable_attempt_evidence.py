"""Retained attempt identity and atomic outcome delivery on disposable PostgreSQL."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
import importlib
import os
from types import SimpleNamespace
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agentflow_core._migration_imports import migration_imports
from agentflow_core.budget import provider_dispatch_attempt as dispatch, provider_dispatch_attempt as dispatch_attempts
from agentflow_core.budget.attempt_evidence import transition_attempt_in_session
from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.database import connection
from agentflow_core.database.migration_models import (
    LLMUsageAdjustment,
    LLMUsageEvent,
    PersistenceOutbox,
    PersistenceOutboxLlmUsage,
)
from agentflow_core.llm import litellm_service as llm, model_dispatch, provider_stream
from agentflow_core.llm.billing import usage_recording
from agentflow_core.llm.billing.llm_usage_writer import insert_llm_usage_event_in_session
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.outbox_service import enqueue_outbox_in_session
from agentflow_core.plugins.budget_context import BudgetContext, BudgetLineageRef, BudgetSubject, budget_context_scope
from agentflow_core.usage_contracts.execution_charges import BillableLineItem, ExecutionCharge, request_ceiling_charge
from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
def deferred_projection(monkeypatch):
    defer_usage_projection(monkeypatch)


def defer_usage_projection(monkeypatch):
    """Exercise durable retry after a real SQL projection transaction fails."""
    project = usage_recording.insert_llm_usage_event_in_session

    async def fail_projection(session, event):
        await project(session, event)
        await session.execute(sa.text("SELECT 1/0"))

    monkeypatch.setattr(usage_recording, "insert_llm_usage_event_in_session", fail_projection)


def upgrade_opening_ledger(sync):
    with Operations.context(MigrationContext.configure(sync)):
        importlib.import_module("agentflow_core.migrations.versions.0388_budget_opening_ledger").upgrade()


@asynccontextmanager
async def isolated_attempts(
    monkeypatch, *, link=True, pool_size=3, legacy_cutoff=True, opening_ledger=False, retirement_certificates=True
):
    url = (os.environ.get("BUDGET_TEST_DATABASE_URL") or os.environ["DATABASE_URL"]).replace(
        "postgresql://", "postgresql+asyncpg://", 1
    )
    if sa.engine.make_url(url).host not in {"localhost", "127.0.0.1", "postgres", "postgresql"}:
        raise RuntimeError("Attempt tests require local disposable PostgreSQL")
    schema = "budget_" + uuid.uuid4().hex
    engine = create_async_engine(
        url, pool_size=pool_size, max_overflow=0, connect_args={"server_settings": {"search_path": schema}}
    )
    async with engine.begin() as conn:
        await conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        await conn.execute(sa.text("CREATE TABLE tenant_config(id UUID PRIMARY KEY, monthly_budget_usd NUMERIC(10,2))"))
        await conn.execute(
            sa.text(
                "CREATE TABLE budget_operations(period_start DATE, operation_id UUID, "
                "PRIMARY KEY(period_start, operation_id))"
            )
        )
        for table in (
            LLMUsageEvent.__table__,
            PersistenceOutbox.__table__,
            PersistenceOutboxLlmUsage.__table__,
            LLMUsageAdjustment.__table__,
        ):
            await conn.run_sync(lambda sync, table=table: table.create(sync))
        migration = importlib.import_module("agentflow_core.migrations.versions.0218_durable_attempt_evidence")

        def upgrade(sync):
            with Operations.context(MigrationContext.configure(sync)):
                migration.upgrade()

        await conn.run_sync(upgrade)
        link_migration = importlib.import_module("agentflow_core.migrations.versions.0219_usage_attempt_link")

        def upgrade_link(sync):
            with Operations.context(MigrationContext.configure(sync)):
                link_migration.upgrade()

        if link:
            await conn.run_sync(upgrade_link)
        recovery_migration = importlib.import_module("agentflow_core.migrations.versions.0220_funder_recovery")

        def upgrade_recovery(sync):
            with Operations.context(MigrationContext.configure(sync)):
                recovery_migration.upgrade()

        await conn.run_sync(upgrade_recovery)
        policy_migration = importlib.import_module("agentflow_core.migrations.versions.0224_funder_policy_changes")

        def upgrade_policy(sync):
            with Operations.context(MigrationContext.configure(sync)):
                policy_migration.upgrade()

        await conn.run_sync(upgrade_policy)
        cutover_migration = importlib.import_module("agentflow_core.migrations.versions.0225_funder_ledger_cutover")

        def upgrade_cutover(sync):
            with Operations.context(MigrationContext.configure(sync)):
                cutover_migration.upgrade()

        await conn.run_sync(upgrade_cutover)
        retirement_migration = importlib.import_module(
            "agentflow_core.migrations.versions.0237_non_dispatch_retirement_fence"
        )

        def upgrade_retirement(sync):
            with Operations.context(MigrationContext.configure(sync)):
                retirement_migration.upgrade()

        await conn.run_sync(upgrade_retirement)

        def upgrade_first_use(sync):
            with Operations.context(MigrationContext.configure(sync)):
                importlib.import_module("agentflow_core.migrations.versions.0238_funder_first_use_barrier").upgrade()

        await conn.run_sync(upgrade_first_use)

        def upgrade_zero_priced_bindings(sync):
            with Operations.context(MigrationContext.configure(sync)):
                importlib.import_module("agentflow_core.migrations.versions.0241_zero_priced_funder_bindings").upgrade()

        await conn.run_sync(upgrade_zero_priced_bindings)

        def upgrade_funding_provider(sync):
            with Operations.context(MigrationContext.configure(sync)):
                importlib.import_module("agentflow_core.migrations.versions.0290_budget_funding_provider").upgrade()

        await conn.run_sync(upgrade_funding_provider)

        def upgrade_hold_expiry(sync):
            with Operations.context(MigrationContext.configure(sync)):
                importlib.import_module("agentflow_core.migrations.versions.0291_funder_hold_expiry").upgrade()
                importlib.import_module("agentflow_core.migrations.versions.0385_estimated_budget_expiry").upgrade()

        await conn.run_sync(upgrade_hold_expiry)

        if legacy_cutoff:
            with migration_imports():
                cutoff_migration = importlib.import_module(
                    "agentflow_core.migrations.versions.0231_legacy_attempt_cutoff"
                )

            def upgrade_cutoff(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    cutoff_migration.upgrade()

            await conn.run_sync(upgrade_cutoff)

        def upgrade_historical_exposure(sync):
            with Operations.context(MigrationContext.configure(sync)):
                importlib.import_module("agentflow_core.migrations.versions.0252_historical_exposure_holds").upgrade()
                importlib.import_module("agentflow_core.migrations.versions.0253_historical_exclusions").upgrade()

        await conn.run_sync(upgrade_historical_exposure)

        def upgrade_enrollment_requests(sync):
            with Operations.context(MigrationContext.configure(sync)):
                importlib.import_module("agentflow_core.migrations.versions.0258_funder_enrollment_requests").upgrade()

        await conn.run_sync(upgrade_enrollment_requests)
        # Current recovery also inspects retirement certificates, even when this
        # fixture deliberately leaves the historical opening-ledger cutover unapplied.
        if retirement_certificates:
            await conn.run_sync(lambda sync: LLMUsageEvent.metadata.tables["funder_period_retirements"].create(sync))
        if opening_ledger:
            await conn.run_sync(upgrade_opening_ledger)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    class TestDatabase:
        async_session_factory = staticmethod(sessions)

    tenant_database = TestDatabase()
    original_get_or_create = connection._tenant_database_registry.get_or_create

    async def database(tenant_name):
        if tenant_name != "budget-disposable":
            return await original_get_or_create(tenant_name)
        return tenant_database

    # Patch the registry lookup, not the imported get_database function: lazy
    # imports in application modules must not retain a disposed test engine.
    monkeypatch.setattr(connection._tenant_database_registry, "get_or_create", database)
    monkeypatch.setattr(usage_recording, "schedule_outbox_apply", lambda *_args: None)
    try:
        async with connection.tenant_context("budget-disposable"):
            yield sessions, engine
    finally:
        async with engine.begin() as conn:
            await conn.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()


def scope(account, *, independent=False):
    subject = BudgetSubject(provider="fabrikam", subject_type="account", subject_id=account)
    return BudgetContext(
        provider="fabrikam",
        attribution_subject=subject,
        funder_subject=subject
        if independent
        else BudgetSubject(provider="fabrikam", subject_type="hq_pool", subject_id="hq"),
        reporting_lineage=(BudgetLineageRef(provider="fabrikam", subject_type="hq", subject_id="hq"),),
    )


async def mark_historical_dispatch(attempt):
    """Seed the old dispatch transition only for populated database migration tests."""
    db = await connection.get_database()
    async with db.async_session_factory() as session, session.begin():
        await transition_attempt_in_session(
            session,
            attempt_id=attempt.attempt_id,
            tenant_id=attempt.tenant_id,
            usage_event_key=attempt.usage_event_key,
            phase="dispatchable",
            payload={},
        )


async def arm(context, *, ceiling=None, dispatchable=True):
    # This fixture exercises retained evidence/recovery below admission. Live
    # dispatch admission is covered separately by test_funder_dispatch_wiring.
    funding = AttemptFundingEvidence(
        tenant_id="budget-disposable",
        captured_at=model_dispatch.datetime.now(timezone.utc),
        context=context,
        user_id=None,
        principal_type="system",
    )
    attempt = await dispatch_attempts.arm_provider_dispatch_attempt(
        tenant_id="budget-disposable",
        usage_event_key=uuid.uuid4().hex,
        dispatch_evidence={
            "funding": funding.model_dump(mode="json", by_alias=True),
            "provider": "openai",
            "model_name": "openai/gpt-5.4-mini",
            "operation": "chat_completion",
            "installation_id": None,
            "billing_scope_id": "local-development",
            "credential_version_id": "local-development",
            "principal_type": "system",
            "request_digest": "a" * 64,
            "reservation_ceiling_usd": str(ceiling) if ceiling is not None else None,
        },
    )
    if dispatchable:
        await mark_historical_dispatch(attempt)
    return attempt


async def record(attempt, *, context=None, model="openai/gpt-5.4-mini", amount=Decimal("0.25"), conversation_id=None):
    charge = ExecutionCharge(
        source="provider_receipt",
        source_reference="receipt:" + attempt.usage_event_key,
        lines=(
            BillableLineItem(
                meter="request_total",
                quantity=Decimal(1),
                unit="request",
                unit_size=Decimal(1),
                unit_price=amount,
                amount=amount,
            ),
        ),
        total=amount,
    )
    return await usage_recording.record_llm_usage_event(
        tenant_id=attempt.tenant_id,
        context=LLMUsageContext(budget_context=context, conversation_id=conversation_id),
        model=model,
        input_tokens=10,
        output_tokens=2,
        cached_tokens=0,
        cache_write_tokens=0,
        success=True,
        total_cost_usd=amount,
        execution_charge=charge,
        installation_id=None,
        billing_scope_id="local-development",
        credential_version_id="local-development",
        provider_dispatch_attempt=attempt,
        usage_event_key=attempt.usage_event_key,
    )


async def test_paid_outcome_keeps_call_time_scope_after_context_changes_and_outbox_delivery(monkeypatch):
    async with isolated_attempts(monkeypatch) as (sessions, engine):
        attempts = [await arm(scope("a")), await arm(scope("b")), await arm(scope("c", independent=True))]
        # Simulate a scope switch while a paid call is in flight. No DB lease
        # remains checked out while the external provider would be running.
        assert engine.pool.checkedout() == 0
        with budget_context_scope(scope("unrelated", independent=True)):
            for attempt in attempts:
                assert await record(attempt, context=scope("unrelated", independent=True))
        async with sessions() as session:
            payloads = (await session.execute(sa.text("SELECT payload FROM persistence_outbox"))).scalars().all()
            for payload in payloads:
                event = LlmUsageOutboxPayload.decode(payload)
                assert await insert_llm_usage_event_in_session(session, event)
                assert not await insert_llm_usage_event_in_session(session, event)
            await session.execute(sa.text("DELETE FROM persistence_outbox"))
            await session.commit()
        # A duplicate terminal delivery after outbox deletion is still a no-op.
        assert await record(attempts[0])
        async with sessions() as session:
            rows = (
                await session.execute(
                    sa.text(
                        "SELECT budget_subject_id, attribution_subject_id, total_cost_usd "
                        "FROM llm_usage_events ORDER BY attribution_subject_id"
                    )
                )
            ).all()
            assert rows == [("hq", "a", Decimal("0.25")), ("hq", "b", Decimal("0.25")), ("c", "c", Decimal("0.25"))]
            links = (
                (await session.execute(sa.text("SELECT provider_attempt_id::text FROM llm_usage_events")))
                .scalars()
                .all()
            )
            assert set(links) == {attempt.attempt_id for attempt in attempts}
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence WHERE phase='settled'"))
                == 3
            )
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_transitions WHERE phase='settled'"))
                == 3
            )


async def test_database_rejects_forged_attempt_links_and_unsettled_deliveries(monkeypatch, deferred_projection):
    async with isolated_attempts(monkeypatch) as (sessions, _engine):
        attempt = await arm(scope("a"))
        unresolved = await arm(scope("b"))
        assert await record(attempt)
        async with sessions() as session:
            payload = (await session.execute(sa.text("SELECT payload FROM persistence_outbox"))).scalar_one()
            assert await insert_llm_usage_event_in_session(session, LlmUsageOutboxPayload.decode(payload))
            await session.commit()

            # Bypass the application decoder: the database itself must reject
            # cross-tenant, cross-attempt and non-terminal ledger deliveries.
            columns = [column.name for column in LLMUsageEvent.__table__.columns if column.name != "id"]
            cases = [
                ({"tenant_name": "'other-tenant'"}, "Usage attempt identity mismatch"),
                ({"provider_attempt_id": "CAST(:other_id AS uuid)"}, "Usage attempt identity mismatch"),
                ({"usage_event_digest": "repeat('0', 64)"}, "Usage requires the retained terminal outcome"),
                (
                    {"usage_event_key": ":other_key", "provider_attempt_id": "NULL"},
                    "Usage requires the retained terminal outcome",
                ),
            ]
            for overrides, error in cases:
                expressions = [overrides.get(column, column) for column in columns]
                with pytest.raises(sa.exc.DBAPIError, match=error):
                    async with session.begin_nested():
                        await session.execute(
                            sa.text(
                                f"INSERT INTO llm_usage_events ({', '.join(columns)}) "
                                f"SELECT {', '.join(expressions)} FROM llm_usage_events "
                                "ON CONFLICT DO NOTHING"
                            ),
                            {"other_id": unresolved.attempt_id, "other_key": unresolved.usage_event_key},
                        )
            with pytest.raises(sa.exc.DBAPIError, match="Usage attempt link is immutable"):
                async with session.begin_nested():
                    await session.execute(sa.text("UPDATE llm_usage_events SET provider_attempt_id = NULL"))
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 1
            assert (
                await session.scalar(sa.text("SELECT provider_attempt_id::text FROM llm_usage_events"))
                == attempt.attempt_id
            )


async def test_attempt_link_upgrade_preserves_history_and_legacy_delivery(monkeypatch, deferred_projection):
    async with isolated_attempts(monkeypatch, link=False) as (sessions, engine):
        attempt = await arm(scope("a"))
        assert await record(attempt)
        async with sessions() as session:
            payload = (await session.execute(sa.text("SELECT payload FROM persistence_outbox"))).scalar_one()
            event = LlmUsageOutboxPayload.decode(payload)
            assert await insert_llm_usage_event_in_session(session, event)
            await session.commit()
            before = await session.scalar(sa.text("SELECT to_jsonb(e) FROM llm_usage_events e"))

        migration = importlib.import_module("agentflow_core.migrations.versions.0219_usage_attempt_link")

        def upgrade(sync):
            with Operations.context(MigrationContext.configure(sync)):
                migration.upgrade()
                migration.downgrade()  # Application rollback preserves the audit link.
                migration.upgrade()

        async with engine.begin() as conn:
            await conn.run_sync(upgrade)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT to_jsonb(e) FROM llm_usage_events e")) == before
            assert not await insert_llm_usage_event_in_session(session, event)
            # Existing writers without retained attempts remain supported.
            legacy_payload = dict(payload, usage_event_key=uuid.uuid4().hex)
            legacy_payload.pop("usage_event_digest")
            assert await insert_llm_usage_event_in_session(session, LlmUsageOutboxPayload.decode(legacy_payload))
            await session.commit()
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events WHERE provider_attempt_id IS NULL"))
                == 2
            )


@pytest.mark.parametrize("independent", [True, False])
async def test_bedrock_stream_settles_scoped_usage_exactly_once(monkeypatch, independent, deferred_projection):
    from agentflow_core.llm.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry

    model = "bedrock/us.anthropic.claude-sonnet-4-6"
    base = "bedrock/anthropic.claude-sonnet-4-6"
    dimensions = {"source_region": "us-east-1", "routing_type": "geo"}
    now = datetime.now(timezone.utc)
    card = ProviderRateCard(
        rate_card_id="bedrock-test",
        billing_scope_id="scope-test",
        provider="bedrock",
        source="provider-published-pricing",
        source_version="test",
        currency="USD",
        effective_from=now,
        entries=tuple(
            ProviderRateEntry(
                model=base,
                operation="chat_completion",
                meter=meter,
                unit="token",
                unit_size=Decimal(1),
                unit_price=Decimal(price),
                dimensions=dimensions,
            )
            for meter, price in [("input_tokens", "0.000003"), ("output_tokens", "0.000015")]
        ),
    )
    plan = ProviderChargePlan(
        installation_id=None,
        billing_scope_id="scope-test",
        credential_version_id="credential-test",
        provider="bedrock",
        operation="chat_completion",
        effective_at=now,
        request_dimensions=dimensions,
        rate_card=card,
    )

    class ProviderStream:
        def __init__(self):
            self.chunks = iter(
                [
                    SimpleNamespace(
                        model=model.removeprefix("bedrock/"),
                        usage=None,
                        choices=[SimpleNamespace(delta=SimpleNamespace(content="done"), finish_reason="stop")],
                    ),
                    SimpleNamespace(
                        model=model.removeprefix("bedrock/"),
                        choices=[],
                        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20),
                    ),
                ]
            )
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            assert not self.closed, "read after provider close"
            chunk = next(self.chunks, None)
            if chunk is None:
                raise StopAsyncIteration
            return chunk

        async def aclose(self):
            self.closed = True

    async with isolated_attempts(monkeypatch) as (sessions, _engine):
        context = LLMUsageContext(budget_context=scope("a", independent=independent))
        event_key = uuid.uuid4().hex
        funding = AttemptFundingEvidence(
            tenant_id="budget-disposable",
            captured_at=now,
            context=context.budget_context,
            user_id=None,
            principal_type="system",
        )
        attempt = await dispatch.arm_provider_dispatch_attempt(
            tenant_id="budget-disposable",
            usage_event_key=event_key,
            dispatch_evidence={
                "funding": funding.model_dump(mode="json", by_alias=True),
                "provider": "bedrock",
                "model_name": model,
                "operation": "chat_completion",
                "installation_id": plan.installation_id,
                "billing_scope_id": plan.billing_scope_id,
                "credential_version_id": plan.credential_version_id,
                "principal_type": "system",
                "request_digest": "b" * 64,
                "rate_card_id": plan.rate_card_id,
            },
        )
        await mark_historical_dispatch(attempt)
        semaphore = asyncio.BoundedSemaphore(1)
        await semaphore.acquire()
        provider = ProviderStream()
        service = llm.LiteLLMService()
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=provider_stream._LLMSlotStream(provider, semaphore.release),
            messages=[],
            model=model,
            context=context,
            stream=True,
            tenant_id="budget-disposable",
            usage_event_key=event_key,
            provider_dispatch_attempt=attempt,
            charge_plan=plan,
        )
        assert len([chunk async for chunk in wrapped]) == 2
        assert provider.closed
        await asyncio.wait_for(semaphore.acquire(), timeout=0.1)
        semaphore.release()
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "settled"
            payload = (
                await session.execute(
                    sa.text("SELECT payload FROM persistence_outbox WHERE handler='record_llm_usage'")
                )
            ).scalar_one()
            event = LlmUsageOutboxPayload.decode(payload)
            assert await insert_llm_usage_event_in_session(session, event)
            assert not await insert_llm_usage_event_in_session(session, event)
            await session.commit()
            row = (
                await session.execute(
                    sa.text(
                        "SELECT attribution_subject_id, budget_subject_id, total_cost_usd, "
                        "input_tokens, output_tokens FROM llm_usage_events"
                    )
                )
            ).one()
            assert row == ("a", "a" if independent else "hq", Decimal("0.0006"), 100, 20)


async def test_unknown_exposure_is_retained_without_a_measured_usage_charge(monkeypatch):
    async with isolated_attempts(monkeypatch) as (sessions, _engine):
        attempt = await arm(scope("a"))
        await dispatch.record_provider_dispatch_unknown(attempt, reason="TimeoutError")
        await dispatch.record_provider_dispatch_unknown(attempt, reason="TimeoutError")
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "unknown"
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
        assert await record(attempt)


async def test_concurrent_terminal_replay_queues_one_effect_and_rejects_divergence(monkeypatch, deferred_projection):
    async with isolated_attempts(monkeypatch) as (sessions, _engine):
        attempt = await arm(scope("a"))
        assert all(await asyncio.gather(*(record(attempt) for _ in range(12))))
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 1
            with pytest.raises(ValueError):
                await transition_attempt_in_session(
                    session,
                    attempt_id=attempt.attempt_id,
                    tenant_id=attempt.tenant_id,
                    usage_event_key=attempt.usage_event_key,
                    phase="settled",
                    payload={"different": True},
                )


async def test_outcome_and_delivery_intent_roll_back_together(monkeypatch, deferred_projection):
    async with isolated_attempts(monkeypatch) as (sessions, _engine):
        attempt = await arm(scope("a"))
        assert await record(attempt)
        async with sessions() as session:
            payload = await session.scalar(sa.text("SELECT payload FROM persistence_outbox"))
        second = await arm(scope("b"))
        payload = dict(payload, usage_event_key=second.usage_event_key)
        payload.pop("usage_event_digest")
        event = LlmUsageOutboxPayload.decode(payload)
        payload = second.funding.attribute(event).to_payload()
        async with sessions() as session:
            await dispatch.prepare_provider_dispatch_finalization_in_session(session, second, payload)
            await enqueue_outbox_in_session(session, "record_llm_usage", payload)
            await session.rollback()
        async with sessions() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT phase FROM provider_attempt_evidence WHERE attempt_id=:id"),
                    {"id": second.attempt_id},
                )
                == "dispatchable"
            )
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 1


async def test_usage_delivery_recovers_after_commit_before_acknowledgement(monkeypatch, deferred_projection):
    from agentflow_core import outbox_service

    async with isolated_attempts(monkeypatch) as (sessions, engine):
        attempt = await arm(scope("a"))
        assert await record(attempt)
        landed = asyncio.Event()
        release = asyncio.Event()

        async def deliver(payload, *, session=None):
            # Exercise the actual claim/retry protocol with the real ledger
            # writer, without provider enrichment or unrelated projection jobs.
            async with sessions() as writer:
                await insert_llm_usage_event_in_session(writer, LlmUsageOutboxPayload.decode(payload))
                await writer.commit()
            landed.set()
            await release.wait()

        monkeypatch.setitem(outbox_service._handlers, "record_llm_usage", deliver)
        task = asyncio.create_task(outbox_service.drain_outbox(limit=1))
        await asyncio.wait_for(landed.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert engine.pool.checkedout() == 0
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 1
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 1
            assert await session.scalar(sa.text("SELECT next_retry_at > NOW() FROM persistence_outbox"))
            # Advance only the disposable row's lease, not the wall clock.
            await session.execute(sa.text("UPDATE persistence_outbox SET next_retry_at = NOW()"))
            await session.commit()
        release.set()
        assert await outbox_service.drain_outbox(limit=1) == 1
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 1
            assert await session.scalar(sa.text("SELECT sum(total_cost_usd) FROM llm_usage_events")) == Decimal("0.25")


async def test_tenant_mismatch_and_evidence_mutation_are_rejected(monkeypatch):
    async with isolated_attempts(monkeypatch) as (sessions, _engine):
        attempt = await arm(scope("a"))
        async with connection.tenant_context("another-tenant"):
            with pytest.raises(ValueError, match="active tenant"):
                await dispatch.record_provider_dispatch_unknown(attempt, reason="stream_interrupted")
            with pytest.raises(ValueError, match="active tenant"):
                await dispatch.provider_charge_outstanding([attempt])
        async with sessions() as session:
            with pytest.raises(ValueError, match="active tenant"):
                await transition_attempt_in_session(
                    session,
                    attempt_id=attempt.attempt_id,
                    tenant_id="another-tenant",
                    usage_event_key=attempt.usage_event_key,
                    phase="unknown",
                    payload={},
                )
            for sql in (
                "DELETE FROM provider_attempt_evidence",
                "UPDATE provider_attempt_evidence SET evidence='{}'::jsonb",
                "DELETE FROM provider_attempt_transitions",
            ):
                with pytest.raises(sa.exc.DBAPIError, match="immutable|append-only"):
                    await session.execute(sa.text(sql))
                await session.rollback()


async def test_estimated_spend_remains_unknown_without_a_usage_row(monkeypatch):
    async with isolated_attempts(monkeypatch) as (sessions, _engine):
        uncertain = await arm(None)
        assert not await usage_recording.record_llm_usage_event(
            tenant_id=uncertain.tenant_id,
            context=None,
            model="openai/gpt-5.4-mini",
            input_tokens=0,
            output_tokens=0,
            cached_tokens=0,
            cache_write_tokens=0,
            success=False,
            usage_event_key=uncertain.usage_event_key,
            provider_dispatch_attempt=uncertain,
            execution_charge=request_ceiling_charge(amount=Decimal(1), reference="reservation", dimensions={}),
            total_cost_usd=Decimal(1),
        )
        async with sessions() as session:
            assert (await session.scalars(sa.text("SELECT phase FROM provider_attempt_evidence"))).all() == ["unknown"]
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0


async def test_period_capture_and_stored_funding_cannot_be_replaced_at_settlement(monkeypatch, deferred_projection):
    async with isolated_attempts(monkeypatch) as (sessions, _engine):
        real_datetime = datetime

        class MonthEnd(datetime):
            @classmethod
            def now(cls, tz=None):
                return real_datetime(2026, 8, 31, 23, 59, 59, tzinfo=timezone.utc).astimezone(tz)

        monkeypatch.setattr(model_dispatch, "datetime", MonthEnd)
        attempt = await arm(scope("a"))
        monkeypatch.setattr(model_dispatch, "datetime", real_datetime)
        assert await record(attempt)
        async with sessions() as session:
            payload = await session.scalar(sa.text("SELECT payload FROM persistence_outbox"))
            event = LlmUsageOutboxPayload.decode(payload)
            assert event.budget_period_start == "2026-08-01"
            assert event.created_at.month == 8
            forged = attempt.funding.model_copy(update={"context": scope("other", independent=True)}).attribute(event)
            with pytest.raises(ValueError, match="captured funding"):
                await dispatch.prepare_provider_dispatch_finalization_in_session(session, attempt, forged.to_payload())


async def test_application_rollback_and_migration_retry_retain_populated_evidence(monkeypatch):
    async with isolated_attempts(monkeypatch) as (sessions, engine):
        attempt = await arm(scope("a"))
        assert await record(attempt)
        async with sessions() as session:
            before = (
                await session.execute(sa.text("SELECT evidence, evidence_digest, phase FROM provider_attempt_evidence"))
            ).all()
        migration = importlib.import_module("agentflow_core.migrations.versions.0218_durable_attempt_evidence")

        def retry(sync):
            with Operations.context(MigrationContext.configure(sync)):
                migration.downgrade()
                migration.upgrade()

        async with engine.begin() as conn:
            await conn.run_sync(retry)
        async with sessions() as session:
            assert (
                await session.execute(sa.text("SELECT evidence, evidence_digest, phase FROM provider_attempt_evidence"))
            ).all() == before
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_transitions")) == 2
            with pytest.raises(sa.exc.DBAPIError, match="immutable"):
                await session.execute(sa.text("DELETE FROM provider_attempt_evidence"))
