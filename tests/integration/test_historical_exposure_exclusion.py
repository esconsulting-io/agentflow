"""Unknown history can be explicitly left unreserved without losing later spend."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import uuid

import pytest
import sqlalchemy as sa

from framework.budget import historical_exposure
from framework.budget.funder_authority import AuthorityConflict, AuthorityUnavailable, ReservationDenied
from framework.budget.funder_delivery import fence_from_row
from framework.budget.funder_reconciliation import RECONCILIATION_ACTOR, reconcile_due_funders
from framework.budget.historical_exposure import list_historical_blockers
from tests.integration.test_budget_repair_cli import operator_stack
from tests.integration.test_durable_attempt_evidence import record
from tests.integration.test_funder_cutover import historical_event
from tests.integration.test_funder_recovery import expire_operator_lease
from tests.integration.test_historical_exposure import apply_hold, stuck_attempt

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def exclude(sessions, fence, attempt, **changes):
    async with sessions() as session:
        digest = await session.scalar(
            sa.text("SELECT evidence_digest FROM provider_attempt_evidence WHERE attempt_id=:id"),
            {"id": uuid.UUID(attempt.attempt_id)},
        )
    args = {
        "attempt_id": uuid.UUID(attempt.attempt_id),
        "expected_evidence_digest": digest,
        "actor": "qa-operator",
        "reason": "Accept historical uncertainty without reserving it",
        "approval_reference": "qa:explicit-unreserved-risk",
    }
    args.update(changes)
    return await historical_exposure.exclude_historical_exposure(sessions, fence, **args)


async def test_expired_worker_rebuild_opens_after_exact_exclusion_and_late_receipt_is_not_lost(monkeypatch):
    from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
    from framework.billing.llm_usage_writer import insert_llm_usage_event_in_session
    from framework.budget.funder_rebuild import rebuild_funder

    async with operator_stack(monkeypatch) as (sessions, _, context, fence, authority, _):
        await historical_event(sessions, fence, "99.90")
        attempt = await stuck_attempt(sessions, context, fence, human=True)
        old_run = uuid.uuid4()
        async with sessions() as session:
            await session.execute(
                sa.text("""INSERT INTO funder_rebuild_runs(run_id,subject_key,period_start,
                epoch,generation,previous_generation,actor,reason,event_cutoff,enrollment_cutoff)
                VALUES(:run,:subject,:period,53,:generation,:generation,:actor,'expired recovery',0,0)"""),
                {
                    "run": old_run,
                    "subject": fence.subject_key,
                    "period": fence.period_start,
                    "generation": fence.generation,
                    "actor": RECONCILIATION_ACTOR,
                },
            )
            await session.execute(
                sa.text("""UPDATE funder_authorities SET epoch=53,lease_token=:run,
                lease_until=clock_timestamp()-interval '1 day'"""),
                {"run": old_run},
            )
            await session.commit()
        assert await reconcile_due_funders(sessions, authority) == {"unavailable": 1}
        assert await exclude(sessions, fence, attempt) == "applied"
        assert await exclude(sessions, fence, attempt) == "existing"
        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert row["status"] == "active" and row["epoch"] == 54
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "unknown"
            assert await session.scalar(sa.text("SELECT count(*) FROM historical_exposure_exclusions")) == 1
            assert await session.scalar(sa.text("SELECT count(*) FROM legacy_attempt_cutoff")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_attempt_bindings")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 1
        target = fence_from_row(row)
        from framework.budget.user_redis import UserCounter, UserRedisCounter

        _, user_settled, user_reserved = await UserRedisCounter(authority.redis).read(
            UserCounter(target.shard, target.period_start, "qa")
        )
        assert (user_settled, user_reserved) == (0, 0)
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("99.90"), 0, 0)
        # Remaining capacity is usable without resetting known spend or caps.
        for _ in range(2):
            next_id = uuid.uuid4()
            assert await authority.reserve(target, next_id, "b" * 64, Decimal("0.01")) == "applied"
            assert await authority.release(target, next_id, "b" * 64, "c" * 64) == "applied"
        assert await list_historical_blockers(sessions, target) == []
        assert await record(attempt, context=context)
        async with sessions() as session:
            payload = await session.scalar(sa.text("SELECT payload FROM persistence_outbox"))
            receipt = LlmUsageOutboxPayload.decode(payload)
            assert await insert_llm_usage_event_in_session(session, receipt)
            assert not await insert_llm_usage_event_in_session(session, receipt)
            await session.commit()
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert row["status"] == "rebuilding" and row["legacy_dirty"]
        await expire_operator_lease(sessions)
        final = await rebuild_funder(sessions, authority, fence_from_row(row), actor="qa", reason="late actual")
        state = await authority.read(final)
        assert (state.settled_usd, state.reserved_usd) == (Decimal("100.15"), 0)
        with pytest.raises(ReservationDenied):
            await authority.reserve(final, uuid.uuid4(), "d" * 64, Decimal("0.01"))


async def test_exclusion_rejects_stale_target_conflicts_and_hold_overlap(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, _, context, fence, _, _):
        attempt = await stuck_attempt(sessions, context, fence)
        with pytest.raises(AuthorityUnavailable):
            await exclude(sessions, replace(fence, generation=uuid.uuid4()), attempt)
        with pytest.raises(AuthorityConflict):
            await exclude(sessions, fence, attempt, expected_evidence_digest="e" * 64)
        assert await exclude(sessions, fence, attempt) == "applied"
        with pytest.raises(AuthorityConflict):
            await exclude(sessions, fence, attempt, approval_reference="different")
        with pytest.raises(AuthorityConflict):
            await apply_hold(sessions, fence, attempt)
        for sql in [
            "DELETE FROM historical_exposure_exclusions",
            "UPDATE historical_exposure_exclusions SET reason='edited'",
        ]:
            async with sessions() as session:
                with pytest.raises(sa.exc.DBAPIError, match="append-only"):
                    await session.execute(sa.text(sql))


async def test_positive_hold_cannot_be_changed_to_unreserved_exclusion(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, _, context, fence, _, _):
        attempt = await stuck_attempt(sessions, context, fence)
        await apply_hold(sessions, fence, attempt)
        with pytest.raises(AuthorityConflict):
            await exclude(sessions, fence, attempt)


@pytest.mark.parametrize("changed", ["subject_key", "period_start", "phase"])
async def test_exclusion_rejects_another_scope_month_or_changed_outcome_without_audit_mutation(monkeypatch, changed):
    async with operator_stack(monkeypatch) as (sessions, _, context, fence, _, _):
        attempt = await stuck_attempt(sessions, context, fence)
        if changed == "phase":
            await record(attempt, context=context)
            with pytest.raises(sa.exc.DBAPIError, match="ineligible"):
                await exclude(sessions, fence, attempt)
        else:
            value = "f" * 64 if changed == "subject_key" else (fence.period_start - timedelta(days=1)).replace(day=1)
            with pytest.raises(AuthorityUnavailable):
                await exclude(sessions, replace(fence, **{changed: value}), attempt)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM historical_exposure_exclusions")) == 0


@pytest.mark.parametrize("operation", ["chat_completion", "embedding"])
@pytest.mark.parametrize("enforce", [False, True])
async def test_new_timeout_retains_its_hold_without_blocking_chat_or_embeddings_even_after_worker_recovery(
    monkeypatch, operation, enforce
):
    from config import settings as config
    from framework.billing.provider_dispatch_attempt import record_provider_dispatch_unknown
    from framework.budget import funder_runtime
    from framework.context.tool_context import service_principal_context
    from framework.llm import litellm_service as llm
    from framework.observability.usage_context import LLMUsageContext
    from tests.unit.framework.billing.test_provider_dispatch_attempt import _price_snapshot

    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", enforce)
    async with operator_stack(monkeypatch) as (sessions, _, context, fence, authority, _):
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        old = await stuck_attempt(sessions, context, fence, unscoped=True)

        async def dispatch(next_operation=operation):
            model = "openai/gpt-5.4-mini" if next_operation == "chat_completion" else "openai/text-embedding-3-small"
            snapshot = replace(_price_snapshot(), model_name=model, operation=next_operation)
            if next_operation == "embedding":
                snapshot = replace(snapshot, rates=tuple(r for r in snapshot.rates if r.meter == "input_tokens"))
            plan = llm.ProviderChargePlan(
                installation_id=None,
                billing_scope_id="billing-scope-test",
                credential_version_id="credential-version-test",
                provider="openai",
                operation=next_operation,
                effective_at=snapshot.source_effective_at,
                request_dimensions=snapshot.request_dimensions,
            )
            request = (
                {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 1}
                if next_operation == "chat_completion"
                else {"input": ["knowledge base document"], "dimensions": 1024}
            )
            with service_principal_context("es268-disposable"):
                return await llm.arm_provider_dispatch_accounting(
                    tenant_id="es268-disposable",
                    model=model,
                    usage_event_key=uuid.uuid4().hex,
                    budget_reservations=None,
                    context=LLMUsageContext(budget_context=context),
                    charge_plan=plan,
                    price_snapshot=snapshot,
                    request_params=request,
                    operation=next_operation,
                )

        with pytest.raises(llm.BudgetEnforcementUnavailable):
            await dispatch()
        await exclude(sessions, fence, old)
        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
        fresh = await dispatch()
        assert fresh is not None
        await record_provider_dispatch_unknown(fresh, reason="QA provider timed out")
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_attempt_bindings")) == 1
        active = fence_from_row(row)
        reserved = (await authority.read(active)).reserved_usd
        assert reserved > 0
        with pytest.raises(sa.exc.DBAPIError, match="ineligible"):
            await exclude(sessions, active, fresh)
        assert (await authority.read(active)).reserved_usd == reserved

        # A timeout holds only its captured ceiling. Other priced work in the
        # same funding pool still obtains dispatch permission without a write-off.
        other_operation = "embedding" if operation == "chat_completion" else "chat_completion"
        next_attempt = await dispatch(other_operation)
        assert next_attempt is not None
        await record_provider_dispatch_unknown(next_attempt, reason="QA second provider timed out")
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert row["status"] == "active" and not row["legacy_dirty"]
            ceilings = await session.scalar(sa.text("SELECT sum(ceiling_usd) FROM funder_attempt_bindings"))
        active = fence_from_row(row)
        state = await authority.read(active)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, ceilings, 2)

        # Fault injection loses the projection, not the durable accounting.
        # The ordinary worker must reopen it with both timeout holds retained.
        await authority.redis.delete(active.state_key)
        await expire_operator_lease(sessions)
        async with sessions() as session:
            await session.execute(sa.text("UPDATE funder_authorities SET reconciled_at=NULL"))
            await session.commit()
        assert await reconcile_due_funders(sessions, authority) == {"checkpointed": 1}
        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert row["status"] == "active" and not row["legacy_dirty"]
            assert await session.scalar(sa.text("SELECT count(*) FROM historical_exposure_exclusions")) == 1
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence WHERE phase='unknown'"))
                == 3
            )
        rebuilt = fence_from_row(row)
        state = await authority.read(rebuilt)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, ceilings, 2)
        assert await list_historical_blockers(sessions, rebuilt) == []
        after_recovery = await dispatch(other_operation)
        assert after_recovery is not None
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_attempt_bindings")) == 3


async def test_exclusion_database_role_and_enrollment_guards_survive_migration_reapply(monkeypatch):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.ext.asyncio import async_sessionmaker

    async with operator_stack(monkeypatch) as (sessions, database, context, fence, _, _):
        attempt = await stuck_attempt(sessions, context, fence)
        async with sessions() as session:
            digest = await session.scalar(sa.text("SELECT evidence_digest FROM provider_attempt_evidence"))
        async with database.connect() as conn:
            schema = await conn.scalar(sa.text("SELECT current_schema()"))
            assert schema.startswith("es268_") and schema.replace("_", "").isalnum()
            await conn.execute(sa.text(f'GRANT USAGE ON SCHEMA "{schema}" TO pg_monitor'))
            await conn.execute(sa.text("GRANT INSERT ON historical_exposure_exclusions TO pg_monitor"))
            await conn.commit()
            await conn.execute(sa.text("SET SESSION AUTHORIZATION pg_monitor"))
            try:
                with pytest.raises(PermissionError, match="Dedicated"):
                    await historical_exposure.exclude_historical_exposure(
                        async_sessionmaker(conn),
                        fence,
                        attempt_id=uuid.UUID(attempt.attempt_id),
                        expected_evidence_digest=digest,
                        actor="qa",
                        reason="unapproved",
                        approval_reference="qa",
                    )
                with pytest.raises(sa.exc.DBAPIError, match="Dedicated"):
                    await conn.execute(
                        sa.text("""INSERT INTO historical_exposure_exclusions(attempt_id,tenant_name,
                        environment,subject_key,period_start,generation,evidence_digest,actor,reason,approval_reference)
                        VALUES(:id,'es268-disposable','test',:subject,:period,:generation,:digest,'qa','qa','qa')"""),
                        {
                            "id": uuid.UUID(attempt.attempt_id),
                            "subject": fence.subject_key,
                            "period": fence.period_start,
                            "generation": fence.generation,
                            "digest": digest,
                        },
                    )
            finally:
                await conn.rollback()
                await conn.execute(sa.text("RESET SESSION AUTHORIZATION"))
        await exclude(sessions, fence, attempt)
        migration = importlib.import_module("migrations.versions.0253_historical_exclusions")

        def reapply(connection):
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
                migration.upgrade()

        async with sessions() as session:
            conn = await session.connection()
            await conn.run_sync(reapply)
            assert await session.scalar(sa.text("SELECT count(*) FROM historical_exposure_exclusions")) == 1
            await session.commit()
        async with sessions() as session:
            with pytest.raises(sa.exc.DBAPIError, match="cannot become"):
                await session.execute(
                    sa.text("""INSERT INTO funder_attempt_bindings(attempt_id,subject_key,
                    period_start,generation,evidence_digest,ceiling_usd) SELECT attempt_id,subject_key,period_start,
                    generation,evidence_digest,0 FROM historical_exposure_exclusions""")
                )
