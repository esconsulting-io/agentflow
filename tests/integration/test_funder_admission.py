"""Provider permission requires durable preparation AND an atomic Redis hold."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import uuid

import pytest
import sqlalchemy as sa

from framework.billing.attempt_funding import AttemptFundingEvidence
from framework.billing.attempt_price_snapshot import AttemptPriceRate, AttemptPriceSnapshot
from framework.billing.provider_dispatch_attempt import arm_provider_dispatch_attempt
from framework.budget.funder_authority import AuthorityUnavailable, ReservationDenied
from framework.budget.funder_delivery import deliver_funder_events
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def prepared(context, *, ceiling=Decimal("1"), conservative=True, dispatchable=False):
    now = datetime.now(timezone.utc)
    snapshot = AttemptPriceSnapshot(
        provider="openai",
        model_name="openai/gpt-5.4-mini",
        operation="chat_completion",
        currency="USD",
        pricing_source="qa-captured-card",
        source_reference=str(uuid.uuid4()),
        source_version="1",
        source_effective_at=now,
        source_digest="a" * 64,
        request_dimensions={},
        rates=(
            AttemptPriceRate(
                meter="input_tokens",
                unit="token",
                unit_size=Decimal(1000000),
                unit_price=Decimal(1),
                rate_entry_id=str(uuid.uuid4()),
            ),
        ),
        conservative=conservative,
        ceiling_usd=ceiling,
    )
    return await arm_provider_dispatch_attempt(
        tenant_id="es268-disposable",
        usage_event_key=uuid.uuid4().hex,
        budget_reservation_release=None,
        dispatchable=dispatchable,
        dispatch_evidence={
            "funding": AttemptFundingEvidence(
                tenant_id="es268-disposable", captured_at=now, context=context, user_id="qa", principal_type="human"
            ).model_dump(mode="json", by_alias=True),
            "provider": snapshot.provider,
            "model_name": snapshot.model_name,
            "operation": snapshot.operation,
            "installation_id": "local-development",
            "billing_scope_id": "local-development",
            "credential_version_id": "local-development",
            "principal_type": "human",
            "request_digest": "b" * 64,
            "price_snapshot": snapshot.to_payload(),
        },
    )


async def test_admission_grants_dispatch_once_and_never_holds_sql_across_redis(monkeypatch):
    from framework.budget.funder_admission import admit_prepared_attempt

    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        attempt = await prepared(context)
        reserve = authority.reserve

        async def checked_reserve(*args):
            assert database.pool.checkedout() == 0
            return await reserve(*args)

        monkeypatch.setattr(authority, "reserve", checked_reserve)
        await admit_prepared_attempt(sessions, authority, attempt, fence)
        with pytest.raises(AuthorityUnavailable, match="pre-dispatch"):
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        state = await authority.read(fence)
        assert (state.reserved_usd, state.active_attempts) == (1, 1)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "dispatchable"
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_transitions")) == 1


async def test_denied_attempt_never_dispatches_or_leaves_phantom_exposure(monkeypatch):
    from framework.budget.funder_admission import admit_prepared_attempt

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await prepared(context, ceiling=Decimal("1001"))
        async with sessions() as session:
            await session.execute(sa.text("UPDATE funder_authorities SET reconciled_at=now()"))
            await session.commit()
        with pytest.raises(ReservationDenied):
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "rejected"
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
            assert await session.scalar(sa.text("SELECT reconciled_at IS NOT NULL FROM funder_authorities"))
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 0, 0)


async def test_estimate_without_captured_inputs_is_rejected_before_redis_reservation(monkeypatch):
    from framework.budget.funder_admission import admit_prepared_attempt

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await prepared(context, conservative=False)
        with pytest.raises(AuthorityUnavailable, match="captured request estimate inputs"):
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        assert (await authority.read(fence)).active_attempts == 0
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_attempt_bindings")) == 0


async def test_lost_reserve_reply_retains_no_dispatch_and_releases_exactly_once(monkeypatch):
    from framework.budget.funder_admission import admit_prepared_attempt

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await prepared(context)
        reserve = authority.reserve

        async def lost_reply(*args):
            await reserve(*args)
            raise AuthorityUnavailable("lost reserve reply")

        monkeypatch.setattr(authority, "reserve", lost_reply)
        with pytest.raises(AuthorityUnavailable, match="lost reserve reply"):
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        assert (await authority.read(fence)).reserved_usd == 1
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "rejected"
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 0
        assert (await authority.read(fence)).reserved_usd == 0


async def test_missing_redis_requests_next_poll_recovery_even_after_recent_audit(monkeypatch):
    from framework.budget.funder_admission import admit_prepared_attempt
    from framework.budget.funder_reconciliation import reconcile_due_funders
    from tests.integration.test_funder_recovery import expire_operator_lease

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await expire_operator_lease(sessions)
        async with sessions() as session:
            await session.execute(sa.text("UPDATE funder_authorities SET reconciled_at=now()"))
            await session.commit()
        await authority.redis.delete(fence.state_key)
        attempt = await prepared(context)
        with pytest.raises(AuthorityUnavailable):
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "rejected"
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
        assert await reconcile_due_funders(sessions, authority) == {"checkpointed": 1}
        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}


async def test_policy_change_between_reserve_and_dispatch_revokes_permission(monkeypatch):
    from framework.budget.funder_admission import admit_prepared_attempt

    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        attempt = await prepared(context)
        reserve = authority.reserve

        async def fence_after_reserve(*args):
            result = await reserve(*args)
            assert database.pool.checkedout() == 0
            async with sessions() as session:
                await session.execute(sa.text("UPDATE funder_authorities SET status='rebuilding'"))
                await session.commit()
            return result

        monkeypatch.setattr(authority, "reserve", fence_after_reserve)
        with pytest.raises(AuthorityUnavailable):
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "rejected"
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM provider_attempt_transitions WHERE phase='dispatchable'")
                )
                == 0
            )
        # The existing reconstruction/delivery lane owns this retained hold;
        # the request must not reset it when generation ownership is uncertain.
        assert (await authority.read(fence)).reserved_usd == 1


async def test_concurrent_redis_failures_reject_attempts_without_deadlocking_authority_lock(monkeypatch):
    from framework.budget.funder_admission import admit_prepared_attempt

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempts = [await prepared(context), await prepared(context)]
        async with sessions() as session:
            await session.execute(sa.text("UPDATE funder_authorities SET reconciled_at=now()"))
            await session.commit()

        arrivals = 0
        both_arrived = asyncio.Event()

        async def fail_after_both_reach_redis(*_args, **_kwargs):
            nonlocal arrivals
            arrivals += 1
            if arrivals == 2:
                both_arrived.set()
            await asyncio.wait_for(both_arrived.wait(), timeout=5)
            raise AuthorityUnavailable("controlled Redis failure")

        monkeypatch.setattr(authority, "reserve", fail_after_both_reach_redis)
        results = await asyncio.wait_for(
            asyncio.gather(
                *(admit_prepared_attempt(sessions, authority, attempt, fence) for attempt in attempts),
                return_exceptions=True,
            ),
            timeout=10,
        )

        assert all(isinstance(result, AuthorityUnavailable) for result in results)
        assert [str(result) for result in results] == ["controlled Redis failure"] * 2
        async with sessions() as session:
            attempt_ids = [uuid.UUID(attempt.attempt_id) for attempt in attempts]
            assert (
                await session.scalar(
                    sa.text("""
                        SELECT count(*) FROM provider_attempt_evidence
                        WHERE attempt_id=ANY(:ids) AND phase='rejected'
                    """),
                    {"ids": attempt_ids},
                )
                == 2
            )
            assert (
                await session.scalar(
                    sa.text("""
                        SELECT count(*) FROM provider_attempt_transitions
                        WHERE attempt_id=ANY(:ids) AND phase='rejected'
                    """),
                    {"ids": attempt_ids},
                )
                == 2
            )
            assert (
                await session.scalar(
                    sa.text("""
                        SELECT count(*) FROM funder_delivery_events
                        WHERE attempt_id=ANY(:ids) AND kind='release'
                    """),
                    {"ids": attempt_ids},
                )
                == 2
            )
            assert await session.scalar(sa.text("SELECT reconciled_at IS NULL FROM funder_authorities"))
