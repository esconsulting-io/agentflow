"""Provider permission requires durable preparation AND an atomic Redis hold."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import uuid

import pytest
import sqlalchemy as sa

from framework.billing import dispatch_admission
from framework.billing.attempt_funding import AttemptFundingEvidence
from framework.billing.attempt_price_snapshot import AttemptPriceRate, AttemptPriceSnapshot
from framework.billing.provider_dispatch_attempt import arm_provider_dispatch_attempt
from framework.budget.errors import BudgetLimitReached, RunBudgetReached
from framework.budget.funder_authority import AuthorityUnavailable, ReservationDenied
from framework.budget.funder_delivery import deliver_funder_events
from framework.budget.run_budget import RunBudget, RunCounter, RunRedisCounter, RunReservationDenied
from framework.budget.user_redis import UserCounter, UserRedisCounter
from framework.llm.providers import litellm_transport
from tests.integration.test_durable_attempt_evidence import mark_historical_dispatch
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def prepared(context, *, ceiling=Decimal("1"), conservative=True, dispatchable=False, run_budget=None):
    now = datetime.now(timezone.utc)
    charged_id = context.charged_principal_id
    kind = "service" if charged_id is not None else "human"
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
    attempt = await arm_provider_dispatch_attempt(
        tenant_id="budget-disposable",
        usage_event_key=uuid.uuid4().hex,
        dispatch_evidence={
            "funding": AttemptFundingEvidence(
                tenant_id="budget-disposable",
                captured_at=now,
                context=context,
                user_id=charged_id if charged_id is not None else "qa",
                principal_type=kind,
                run_budget=run_budget,
            ).model_dump(mode="json", by_alias=True),
            "provider": snapshot.provider,
            "model_name": snapshot.model_name,
            "operation": snapshot.operation,
            "installation_id": None,
            "billing_scope_id": "local-development",
            "credential_version_id": "local-development",
            "principal_type": kind,
            "request_digest": "b" * 64,
            "price_snapshot": snapshot.to_payload(),
        },
    )
    if dispatchable:
        await mark_historical_dispatch(attempt)
    return attempt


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


async def _phases(sessions) -> dict[str, int]:
    async with sessions() as session:
        rows = await session.execute(sa.text("SELECT phase, count(*) FROM provider_attempt_evidence GROUP BY phase"))
        return dict(rows.all())


def _run_budget(cap: str) -> RunBudget:
    return RunBudget(run_id=f"eval_{uuid.uuid4().hex[:24]}", cap_usd=Decimal(cap))


async def test_concurrent_calls_racing_for_a_runs_last_dollar_admit_exactly_one(monkeypatch):
    """Fails when the run cap is not reserved atomically before dispatch: both racers would be admitted.

    The denied racer must also leave the monthly counters untouched, because the
    run cap is reserved first and is the reason for the denial.
    """
    from framework.budget.funder_admission import admit_prepared_attempt

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        budget = _run_budget("2")
        runs = RunRedisCounter(authority.redis)
        run = RunCounter(fence.shard, budget.run_id)
        await admit_prepared_attempt(sessions, authority, await prepared(context, run_budget=budget), fence)
        racers = [await prepared(context, run_budget=budget) for _ in range(2)]

        results = await asyncio.gather(
            *(admit_prepared_attempt(sessions, authority, racer, fence) for racer in racers), return_exceptions=True
        )

        assert results.count(None) == 1
        assert [(type(result), str(result)) for result in results if result is not None] == [
            (RunReservationDenied, "run_capacity")
        ]
        assert (await runs.read(run))[1:] == (0, 2)
        assert (await authority.read(fence)).reserved_usd == 2
        users = UserRedisCounter(authority.redis)
        assert (await users.read(UserCounter(fence.shard, fence.period_start, "qa")))[1:] == (0, 2)
        assert await _phases(sessions) == {"dispatchable": 2, "rejected": 1}
        # The denial's no-spend release reaches every counter once and changes none of them.
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 1
        assert (await runs.read(run))[1:] == (0, 2)
        assert (await authority.read(fence)).reserved_usd == 2


async def test_uncertain_run_hold_is_kept_until_the_actual_charge_replaces_it_exactly_once(monkeypatch):
    """Fails when an interrupted dispatch frees run capacity, or settlement releases the hold twice.

    Admission checks the pre-dispatch estimate; the settled charge is recorded in
    full even above it, and then denies further calls. The rebuilt projection must
    equal the live one: the run counter has no ledger of its own.
    """
    from config import settings as config
    from framework.budget import funder_delivery
    from framework.budget.funder_admission import admit_prepared_attempt
    from framework.workers import funder_recovery_worker as worker
    from tests.integration.test_durable_attempt_evidence import record

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        budget = _run_budget("0.15")
        runs = RunRedisCounter(authority.redis)
        run = RunCounter(fence.shard, budget.run_id)
        attempt = await prepared(context, ceiling=Decimal("0.10"), run_budget=budget)
        await admit_prepared_attempt(sessions, authority, attempt, fence)
        monkeypatch.setattr(funder_delivery, "STALE_AGE_SECONDS", 0)
        assert await funder_delivery.recover_funder_reservations(sessions, tenant_id="budget-disposable") == 1
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 0
        assert (await runs.read(run))[1:] == (0, Decimal("0.10"))
        with pytest.raises(RunReservationDenied, match="run_capacity"):
            await admit_prepared_attempt(
                sessions, authority, await prepared(context, ceiling=Decimal("0.10"), run_budget=budget), fence
            )

        # The late receipt (0.25) exceeds the 0.10 estimate and is charged in full, once.
        await record(attempt)
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 2
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 0
        assert (await runs.read(run))[1:] == (Decimal("0.25"), 0)

        await authority.redis.delete(run.prefix + ":users")
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(worker, "get_async_session", sessions)
        token = worker._authority.set(authority)
        try:
            assert await worker._reconcile_run_counters("budget-disposable", only_missing=True)
        finally:
            worker._authority.reset(token)
        assert (await runs.read(run))[1:] == (Decimal("0.25"), 0)
        with pytest.raises(RunReservationDenied, match="run_capacity"):
            await admit_prepared_attempt(
                sessions, authority, await prepared(context, ceiling=Decimal("0.01"), run_budget=budget), fence
            )


async def test_run_and_monthly_caps_each_deny_when_tighter_with_distinct_errors(monkeypatch):
    """Fails when a run-cap denial is reported as a monthly budget, or a run cap masks the monthly one.

    Real dispatch accounting: the run cap is captured from the bound principal,
    and each denial happens before the provider SDK with a known no-spend outcome.
    """
    from config import settings as config
    from framework.budget import funder_runtime
    from framework.context.tool_context import current_auth_principal
    from framework.observability.usage_context import LLMUsageContext
    from framework.services.agent_chat_error_classifier import classify_agent_chat_error
    from tests.component.llm.test_litellm_service_core import _local_charge_plan
    from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
    from tests.fixtures.provider_prices import captured_chat_price_snapshot

    async with recovery_stack(monkeypatch, user_cap=Decimal("0.60")) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        user_id = canonical_test_user_id(f"run-cap-{uuid.uuid4().hex}")
        async with sessions() as session:
            await session.execute(
                sa.text("INSERT INTO user_budget_config(user_id, monthly_budget_usd) VALUES (:user, 0.60)"),
                {"user": user_id},
            )
            await session.commit()

        async def dispatch(run_budget: RunBudget):
            principal = authenticated_principal_fixture(
                user_id=user_id,
                tenant_name="budget-disposable",
                runtime_budget_context=context,
                runtime_run_budget=run_budget,
            )
            token = current_auth_principal.set(principal)
            try:
                # 1000 input tokens and 125000 output tokens reserve 0.25025 USD per call.
                return await dispatch_admission.arm_provider_dispatch_accounting(
                    tenant_id="budget-disposable",
                    model="openai/gpt-5.4-mini",
                    usage_event_key=uuid.uuid4().hex,
                    price_snapshot=captured_chat_price_snapshot(),
                    charge_plan=_local_charge_plan("openai/gpt-5.4-mini"),
                    request_params={"messages": [{"role": "user", "content": "hello"}], "max_tokens": 125000},
                    context=LLMUsageContext(budget_context=context),
                )
            finally:
                current_auth_principal.reset(token)

        tight_run = _run_budget("0.30")
        assert await dispatch(tight_run) is not None
        with pytest.raises(RunBudgetReached) as run_denial:
            await dispatch(tight_run)
        assert str(run_denial.value.__cause__) == "run_capacity"
        assert str(run_denial.value) == (
            "Not enough unreserved budget for this provider call. "
            "The run cap includes settled charges and pending reservations. No provider request was sent."
        )
        assert classify_agent_chat_error(exc=run_denial.value)["error_category"] == "run_budget"

        roomy_run = _run_budget("5")
        assert await dispatch(roomy_run) is not None
        with pytest.raises(BudgetLimitReached) as monthly_denial:
            await dispatch(roomy_run)
        assert str(monthly_denial.value.__cause__) == "user_capacity"

        runs = RunRedisCounter(authority.redis)
        assert (await runs.read(RunCounter(fence.shard, tight_run.run_id)))[1:] == (0, Decimal("0.25025"))
        # The monthly denial came after the roomy run's reservation; its release is delivered below.
        assert (await runs.read(RunCounter(fence.shard, roomy_run.run_id)))[1:] == (0, Decimal("0.50050"))
        assert await _phases(sessions) == {"dispatchable": 2, "rejected": 2}
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 2
        assert (await runs.read(RunCounter(fence.shard, roomy_run.run_id)))[1:] == (0, Decimal("0.25025"))
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0


async def test_uncapped_call_is_admitted_on_monthly_caps_alone_without_a_run_projection(monkeypatch):
    """Fails when a call without a run cap is made to depend on run admission state.

    With a run projection lost after run exposure was recorded, a capped call
    must fail closed while an uncapped call is admitted exactly as before the
    run cap existed.
    """
    from framework.budget.funder_admission import admit_prepared_attempt

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await admit_prepared_attempt(sessions, authority, await prepared(context, run_budget=_run_budget("5")), fence)
        run_keys = [key async for key in authority.redis.scan_iter(match=RunCounter(fence.shard, "x").prefix + ":*")]
        await authority.redis.delete(*run_keys)
        with pytest.raises(AuthorityUnavailable, match="run_projection_missing"):
            await admit_prepared_attempt(
                sessions, authority, await prepared(context, run_budget=_run_budget("5")), fence
            )

        await admit_prepared_attempt(sessions, authority, await prepared(context), fence)

        assert (await authority.read(fence)).reserved_usd == 2
        users = UserRedisCounter(authority.redis)
        assert (await users.read(UserCounter(fence.shard, fence.period_start, "qa")))[1:] == (0, 2)
        assert await _phases(sessions) == {"dispatchable": 2, "rejected": 1}
