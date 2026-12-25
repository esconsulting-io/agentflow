"""Workspace admission must not bypass the initiating human's saved cap."""

import asyncio
from decimal import Decimal
import importlib
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core._migration_imports import migration_imports
from agentflow_core.budget.funder_admission import admit_prepared_attempt
from agentflow_core.budget.funder_authority import AuthorityUnavailable, ReservationDenied
from agentflow_core.budget.funder_delivery import deliver_funder_events
from agentflow_core.budget.funder_enrollment import enroll_funder
from agentflow_core.budget.user_reconciliation import reconcile_users
from agentflow_core.budget.user_redis import UserReservationDenied
from agentflow_core.database.migration_models import UserBudgetConfig
from tests.integration.test_funder_admission import prepared
from tests.integration.test_funder_enrollment import enrollment_stack, historical_event
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def user_baseline(sessions, authority, fence):
    assert await reconcile_users(
        sessions, authority, tenant_id="budget-disposable", shard=fence.shard, period_start=fence.period_start
    )


@pytest.mark.parametrize("cap,denied", [("6.50", False), ("6.49", True)])
async def test_user_admission_counts_multiple_adjustments_once_and_excludes_other_users(monkeypatch, cap, denied):
    async with recovery_stack(monkeypatch, user_cap=Decimal(cap), opening_amounts=(("3", "qa"), ("100", "other"))) as (
        sessions,
        _,
        context,
        fence,
        authority,
    ):
        async with sessions() as session:
            rows = (await session.execute(sa.text("SELECT user_id,id FROM llm_usage_events"))).all()
            ids = dict(rows)
        event, other = ids["qa"], ids["other"]
        async with sessions() as session:
            for event_id, amount in ((event, "2"), (event, "0.5"), (other, "100")):
                await session.execute(
                    sa.text("""
                    INSERT INTO llm_usage_adjustments
                        (adjustment_key,usage_event_id,amount_usd,currency,actor_id,reason,adjustment_digest)
                    VALUES (:key,:event,:amount,'USD','qa','correction',repeat('a',64))
                """),
                    {"key": uuid.uuid4().hex, "event": event_id, "amount": Decimal(amount)},
                )
            await session.commit()
        from agentflow_core.budget.funder_delivery import fence_from_row
        from agentflow_core.budget.funder_reconciliation import reconcile_due_funders

        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
        async with sessions() as session:
            current = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
        fence = fence_from_row(current)
        await user_baseline(sessions, authority, fence)
        attempt = await prepared(context)
        if denied:
            # The denial names the user's own counter, so chat reports user_budget, not the funder cap.
            with pytest.raises(UserReservationDenied, match="user_capacity"):
                await admit_prepared_attempt(sessions, authority, attempt, fence)
        else:
            await admit_prepared_attempt(sessions, authority, attempt, fence)


async def test_accepted_opening_attempt_preserves_user_cap_and_late_receipt(monkeypatch):
    from agentflow_core.budget.funder_delivery import fence_from_row
    from agentflow_core.budget.funder_reconciliation import reconcile_due_funders
    from agentflow_core.llm.billing.llm_usage_writer import insert_llm_usage_event_in_session
    from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload
    from tests.integration.test_durable_attempt_evidence import record

    async with enrollment_stack(monkeypatch, user_cap=Decimal("1"), legacy_cutoff=False, opening_ledger=False) as (
        sessions,
        database,
        context,
        fence,
        authority,
    ):
        await historical_event(sessions, fence, "0.50", user_id="qa")
        old = await prepared(context, dispatchable=True)
        async with database.begin() as connection:
            await connection.run_sync(UserBudgetConfig.__table__.create)

            def upgrade(sync):
                with Operations.context(MigrationContext.configure(sync)), migration_imports():
                    importlib.import_module("agentflow_core.migrations.versions.0231_legacy_attempt_cutoff").upgrade()

            await connection.run_sync(upgrade)
        from tests.integration.test_durable_attempt_evidence import upgrade_opening_ledger

        async with database.begin() as connection:
            await connection.run_sync(upgrade_opening_ledger)
        target = await enroll_funder(
            sessions, authority, fence, actor="qa", reason="opening exposure accepted", context=context
        )
        await user_baseline(sessions, authority, target)
        first = await prepared(context, ceiling=Decimal("0.50"))
        await admit_prepared_attempt(sessions, authority, first, target)
        assert (await authority.read(target)).reserved_usd == Decimal("0.50")
        await record(first)
        await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
        assert (await authority.read(target)).settled_usd == Decimal("0.75")
        denied = await prepared(context, ceiling=Decimal("0.26"))
        with pytest.raises(ReservationDenied, match="user_capacity"):
            await admit_prepared_attempt(sessions, authority, denied, target)
        await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
        await reconcile_due_funders(sessions, authority)
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.75"), 0, 0)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM legacy_attempt_cutoff")) == 1
            assert (
                await session.scalar(
                    sa.text("SELECT phase FROM provider_attempt_evidence WHERE attempt_id=:id"), {"id": old.attempt_id}
                )
                == "dispatchable"
            )
            for statement in (
                "DELETE FROM legacy_attempt_cutoff",
                "INSERT INTO legacy_attempt_cutoff SELECT * FROM legacy_attempt_cutoff",
                "UPDATE legacy_attempt_cutoff SET accepted_at=now()",
            ):
                with pytest.raises(sa.exc.DBAPIError, match="append-only"):
                    await session.execute(sa.text(statement))
                await session.rollback()
            with pytest.raises(sa.exc.DBAPIError, match="Opening attempt already belongs to the frozen ledger"):
                await session.execute(
                    sa.text("""
                    INSERT INTO funder_attempt_bindings
                        (attempt_id,subject_key,period_start,generation,evidence_digest,ceiling_usd)
                    SELECT :old,subject_key,period_start,generation,evidence_digest,ceiling_usd
                    FROM funder_attempt_bindings WHERE attempt_id=:new
                """),
                    {"old": old.attempt_id, "new": first.attempt_id},
                )
            await session.rollback()
        # A late real receipt is still counted once, not discarded or counted
        # both as a legacy charge and an enrolled settlement.
        await record(old)
        async with sessions() as session:
            payloads = (await session.execute(sa.text("SELECT payload FROM persistence_outbox"))).scalars().all()
            for payload in payloads:
                event = LlmUsageOutboxPayload.decode(payload)
                assert await insert_llm_usage_event_in_session(session, event)
                assert not await insert_llm_usage_event_in_session(session, event)
            await session.execute(sa.text("DELETE FROM persistence_outbox"))
            await session.commit()
        assert await reconcile_due_funders(sessions, authority) == {"checkpointed": 1}
        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
        recovered = fence_from_row(row)
        assert (await authority.read(recovered)).settled_usd == Decimal("1.00")
        assert await record(old)
        await reconcile_due_funders(sessions, authority)
        assert (await authority.read(recovered)).settled_usd == Decimal("1.00")


async def test_workspace_cap_still_denies_when_user_has_headroom(monkeypatch):
    async with recovery_stack(monkeypatch, user_cap=Decimal("2000")) as (sessions, _, context, fence, authority):
        attempt = await prepared(context, ceiling=Decimal("1001"))
        with pytest.raises(ReservationDenied) as denied:
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        assert type(denied.value) is ReservationDenied
        await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
        state = await authority.read(fence)
        assert (state.reserved_usd, state.settled_usd, state.active_attempts) == (0, 0, 0)


async def test_user_without_override_uses_saved_policy_default(monkeypatch):
    async with recovery_stack(monkeypatch, user_cap=Decimal("200")) as (sessions, _, context, fence, authority):
        async with sessions() as session:
            await session.execute(sa.delete(UserBudgetConfig))
            await session.commit()
        attempt = await prepared(context, ceiling=Decimal("101"))
        with pytest.raises(ReservationDenied, match="user_capacity"):
            await admit_prepared_attempt(sessions, authority, attempt, fence)


async def test_unbound_user_attempt_is_refused_before_dispatch(monkeypatch):
    async with recovery_stack(monkeypatch, user_cap=Decimal("1")) as (sessions, _, context, fence, authority):
        with pytest.raises(sa.exc.DBAPIError, match="requires a funder binding"):
            await prepared(context, dispatchable=True)
        state = await authority.read(fence)
        assert (state.reserved_usd, state.settled_usd, state.active_attempts) == (0, 0, 0)


async def test_settled_attempt_is_not_counted_again_as_ledger_spend(monkeypatch):
    from tests.integration.test_durable_attempt_evidence import record

    async with recovery_stack(monkeypatch, user_cap=Decimal("1")) as (sessions, _, context, fence, authority):
        first = await prepared(context)
        await admit_prepared_attempt(sessions, authority, first, fence)
        await record(first)
        await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
        second = await prepared(context, ceiling=Decimal("0.75"))
        await admit_prepared_attempt(sessions, authority, second, fence)
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd) == (Decimal("0.25"), Decimal("0.75"))
        third = await prepared(context, ceiling=Decimal("0.01"))
        with pytest.raises(ReservationDenied, match="user_capacity"):
            await admit_prepared_attempt(sessions, authority, third, fence)


async def test_rebuild_does_not_restore_user_headroom_held_by_an_unresolved_attempt(monkeypatch):
    from agentflow_core.budget.funder_rebuild import rebuild_funder
    from tests.integration.test_funder_recovery import expire_operator_lease

    async with recovery_stack(monkeypatch, user_cap=Decimal("1")) as (sessions, _, context, fence, authority):
        first = await prepared(context)
        await admit_prepared_attempt(sessions, authority, first, fence)
        await expire_operator_lease(sessions)
        target = await rebuild_funder(sessions, authority, fence, actor="qa", reason="retain user exposure")
        second = await prepared(context)
        with pytest.raises(ReservationDenied, match="user_capacity"):
            await admit_prepared_attempt(sessions, authority, second, target)
        await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 1, 1)


async def test_existing_user_spend_survives_cutover_and_denies_only_user_capacity(monkeypatch):
    async with enrollment_stack(monkeypatch, user_cap=Decimal("10"), opening_amounts=(("9.50", "qa"),)) as (
        sessions,
        database,
        context,
        fence,
        authority,
    ):
        async with database.begin() as connection:
            await connection.run_sync(UserBudgetConfig.__table__.create)
        target = await enroll_funder(
            sessions, authority, fence, actor="qa", reason="existing user limits and spend", context=context
        )
        await user_baseline(sessions, authority, target)
        attempt = await prepared(context)
        with pytest.raises(ReservationDenied, match="user_capacity"):
            await admit_prepared_attempt(sessions, authority, attempt, target)
        await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("9.50"), 0, 0)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT sum(total_cost_usd) FROM llm_usage_events")) == Decimal("9.50")
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "rejected"


async def test_concurrent_chats_cannot_bypass_saved_user_cap_with_workspace_headroom(monkeypatch):
    async with recovery_stack(monkeypatch, user_cap=Decimal("1")) as (sessions, _, context, fence, authority):
        attempts = [await prepared(context), await prepared(context)]
        results = await asyncio.gather(
            *(admit_prepared_attempt(sessions, authority, attempt, fence) for attempt in attempts),
            return_exceptions=True,
        )
        assert sum(result is None for result in results) == 1
        assert sum(isinstance(result, ReservationDenied) for result in results) == 1
        async with sessions() as session:
            phases = (await session.execute(sa.text("SELECT phase FROM provider_attempt_evidence"))).scalars().all()
            assert sorted(phases) == ["dispatchable", "rejected"]
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
        await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 1, 1)


async def test_user_cap_lowered_during_workspace_reserve_blocks_dispatch(monkeypatch):
    async with recovery_stack(monkeypatch, user_cap=Decimal("10")) as (sessions, database, context, fence, authority):
        attempt = await prepared(context)
        reserve = authority.reserve

        async def lower_cap_after_reserve(*args):
            result = await reserve(*args)
            assert database.pool.checkedout() == 0
            async with sessions() as session:
                await session.execute(
                    sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": "user_budget:qa"},
                )
                await session.execute(sa.update(UserBudgetConfig).values(monthly_budget_usd=Decimal("0.50")))
                await session.commit()
            return result

        monkeypatch.setattr(authority, "reserve", lower_cap_after_reserve)
        with pytest.raises(AuthorityUnavailable, match="User cap changed"):
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 0, 0)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "rejected"


@pytest.mark.parametrize("provider", ["slack", "teams"])
async def test_chat_bot_limit_survives_settlement_and_rebuild_with_human_caps_disabled(monkeypatch, provider):
    from agentflow_core.slack.identity import slack_bot_identity
    from agentflow_core.teams.identity import teams_bot_identity
    from tests.integration.test_durable_attempt_evidence import record

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        make_identity = slack_bot_identity if provider == "slack" else teams_bot_identity
        bot_id = make_identity("budget-disposable", uuid.uuid4()).user_id
        other_bot_id = make_identity("budget-disposable", uuid.uuid4()).user_id
        async with sessions() as session:
            await session.execute(
                sa.insert(UserBudgetConfig).values(
                    [
                        {"user_id": bot_id, "monthly_budget_usd": Decimal("1")},
                        {"user_id": other_bot_id, "monthly_budget_usd": Decimal("2000")},
                    ]
                )
            )
            await session.commit()
        bot_context = context.model_copy(update={"charged_principal_id": bot_id})
        other_context = context.model_copy(update={"charged_principal_id": other_bot_id})
        candidates = [await prepared(bot_context, ceiling=Decimal("0.60")) for _ in range(2)]
        results = await asyncio.gather(
            *(admit_prepared_attempt(sessions, authority, candidate, fence) for candidate in candidates),
            return_exceptions=True,
        )
        assert sum(isinstance(result, UserReservationDenied) for result in results) == 1
        accepted = [
            candidate
            for candidate, result in zip(candidates, results, strict=True)
            if not isinstance(result, BaseException)
        ]
        assert len(accepted) == 1
        await record(accepted[0])
        await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
        await user_baseline(sessions, authority, fence)
        after_restart = await prepared(bot_context, ceiling=Decimal("0.76"))
        with pytest.raises(UserReservationDenied, match="user_capacity"):
            await admit_prepared_attempt(sessions, authority, after_restart, fence)
        independent = await prepared(other_context, ceiling=Decimal("1.10"))
        await admit_prepared_attempt(sessions, authority, independent, fence)
        tenant_denied = await prepared(other_context, ceiling=Decimal("1001"))
        with pytest.raises(ReservationDenied) as error:
            await admit_prepared_attempt(sessions, authority, tenant_denied, fence)
        assert type(error.value) is ReservationDenied
        state = await authority.read(fence)
        assert state.settled_usd == Decimal("0.25")
        assert state.reserved_usd == Decimal("1.10")


@pytest.mark.parametrize("cap_source", ["override", "policy"])
async def test_paused_zero_user_cap_denies_before_dispatch_without_holds(monkeypatch, cap_source):
    from agentflow_core.budget.active_policy import get_active_budget_policy_in_session
    from agentflow_core.budget.user_admission import user_caps_in_session

    stack = (
        enrollment_stack(monkeypatch, user_cap=Decimal(0))
        if cap_source == "policy"
        else recovery_stack(monkeypatch, user_cap=Decimal(0))
    )
    async with stack as (sessions, database, context, fence, authority):
        if cap_source == "policy":
            async with database.begin() as connection:
                await connection.run_sync(UserBudgetConfig.__table__.create)
            fence = await enroll_funder(sessions, authority, fence, context=context, actor="qa", reason="Paused user")
        async with sessions() as session:
            active = await get_active_budget_policy_in_session(session, policy_id="default")
            assert (await user_caps_in_session(session, policy=active, user_ids=["qa"]))["qa"] == 0
        attempt = await prepared(context)
        with pytest.raises(UserReservationDenied, match="user_capacity"):
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
        state = await authority.read(fence)
        assert (state.reserved_usd, state.settled_usd, state.active_attempts) == (0, 0, 0)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "rejected"
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
