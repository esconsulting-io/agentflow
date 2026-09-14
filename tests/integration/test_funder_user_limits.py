"""Workspace admission must not bypass the initiating human's saved cap."""

import asyncio
from decimal import Decimal

import pytest
import sqlalchemy as sa

from framework.budget.funder_admission import admit_prepared_attempt
from framework.budget.funder_authority import AuthorityUnavailable, ReservationDenied
from framework.budget.funder_cutover import cutover_funder
from framework.budget.funder_delivery import deliver_funder_events
from framework.database.migration_models import UserBudgetConfig
from tests.integration.test_funder_admission import prepared
from tests.integration.test_funder_cutover import cutover_stack, historical_event
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_workspace_cap_still_denies_when_user_has_headroom(monkeypatch):
    async with recovery_stack(monkeypatch, user_cap=Decimal("2000")) as (sessions, _, context, fence, authority):
        attempt = await prepared(context, ceiling=Decimal("1001"))
        with pytest.raises(ReservationDenied):
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        await deliver_funder_events(sessions, authority, tenant_id="es268-disposable")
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


async def test_unenrolled_unknown_user_attempt_cannot_be_treated_as_headroom(monkeypatch):
    async with recovery_stack(monkeypatch, user_cap=Decimal("100")) as (sessions, _, context, fence, authority):
        await prepared(context, dispatchable=True)
        attempt = await prepared(context)
        with pytest.raises(AuthorityUnavailable, match="User exposure"):
            await admit_prepared_attempt(sessions, authority, attempt, fence)


async def test_settled_attempt_is_not_counted_again_as_ledger_spend(monkeypatch):
    from tests.integration.test_durable_attempt_evidence import record

    async with recovery_stack(monkeypatch, user_cap=Decimal("1")) as (sessions, _, context, fence, authority):
        first = await prepared(context)
        await admit_prepared_attempt(sessions, authority, first, fence)
        await record(first)
        await deliver_funder_events(sessions, authority, tenant_id="es268-disposable")
        second = await prepared(context, ceiling=Decimal("0.75"))
        await admit_prepared_attempt(sessions, authority, second, fence)
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd) == (Decimal("0.25"), Decimal("0.75"))
        third = await prepared(context, ceiling=Decimal("0.01"))
        with pytest.raises(ReservationDenied, match="user_capacity"):
            await admit_prepared_attempt(sessions, authority, third, fence)


async def test_rebuild_does_not_restore_user_headroom_held_by_an_unresolved_attempt(monkeypatch):
    from framework.budget.funder_rebuild import rebuild_funder
    from tests.integration.test_funder_recovery import expire_operator_lease

    async with recovery_stack(monkeypatch, user_cap=Decimal("1")) as (sessions, _, context, fence, authority):
        first = await prepared(context)
        await admit_prepared_attempt(sessions, authority, first, fence)
        await expire_operator_lease(sessions)
        target = await rebuild_funder(sessions, authority, fence, actor="qa", reason="retain user exposure")
        second = await prepared(context)
        with pytest.raises(ReservationDenied, match="user_capacity"):
            await admit_prepared_attempt(sessions, authority, second, target)
        await deliver_funder_events(sessions, authority, tenant_id="es268-disposable")
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 1, 1)


async def test_existing_user_spend_survives_cutover_and_denies_only_user_capacity(monkeypatch):
    async with cutover_stack(monkeypatch, user_cap=Decimal("10")) as (sessions, database, context, fence, authority):
        async with database.begin() as connection:
            await connection.run_sync(UserBudgetConfig.__table__.create)
        await historical_event(sessions, fence, "9.50", user_id="qa")
        target = await cutover_funder(
            sessions, authority, fence, actor="qa", reason="existing user limits and spend", writers_quiesced=True
        )
        attempt = await prepared(context)
        with pytest.raises(ReservationDenied, match="user_capacity"):
            await admit_prepared_attempt(sessions, authority, attempt, target)
        await deliver_funder_events(sessions, authority, tenant_id="es268-disposable")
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
        await deliver_funder_events(sessions, authority, tenant_id="es268-disposable")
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
        with pytest.raises(ReservationDenied):
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        await deliver_funder_events(sessions, authority, tenant_id="es268-disposable")
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 0, 0)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "rejected"
