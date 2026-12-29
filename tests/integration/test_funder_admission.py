"""Provider permission requires durable preparation AND an atomic Redis hold."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.budget.errors import BudgetLimitReached, RunBudgetReached
from agentflow_core.budget.funder_authority import AuthorityUnavailable, ReservationDenied
from agentflow_core.budget.funder_delivery import deliver_funder_events
from agentflow_core.budget.provider_dispatch_attempt import arm_provider_dispatch_attempt
from agentflow_core.budget.run_budget import RunCounter, RunRedisCounter, RunReservationDenied, run_admission_scope
from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
from agentflow_core.llm.billing import dispatch_admission
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.plugins.budget_context import RunBudget
from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceRate, AttemptPriceSnapshot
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
    from agentflow_core.budget.funder_admission import admit_prepared_attempt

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
    from agentflow_core.budget.funder_admission import admit_prepared_attempt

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
    from agentflow_core.budget.funder_admission import admit_prepared_attempt

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await prepared(context, conservative=False)
        with pytest.raises(AuthorityUnavailable, match="captured request estimate inputs"):
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        assert (await authority.read(fence)).active_attempts == 0
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_attempt_bindings")) == 0


async def test_lost_reserve_reply_retains_no_dispatch_and_releases_exactly_once(monkeypatch):
    from agentflow_core.budget.funder_admission import admit_prepared_attempt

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
    from agentflow_core.budget.funder_admission import admit_prepared_attempt
    from agentflow_core.budget.funder_reconciliation import reconcile_due_funders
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
    from agentflow_core.budget.funder_admission import admit_prepared_attempt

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
    from agentflow_core.budget.funder_admission import admit_prepared_attempt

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


async def test_run_queue_allows_progress_but_not_an_unresolved_hold(monkeypatch):
    """A queue can outlast one admission window without allowing a stalled hold to block forever."""
    from types import SimpleNamespace

    from agentflow_core.budget import user_redis
    from agentflow_core.budget.funder_admission import admit_prepared_attempt

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        budget = _run_budget("1")
        runs = RunRedisCounter(authority.redis)
        counter = RunCounter(fence.shard, budget.run_id)
        first = await prepared(context, ceiling=Decimal("0.5"), run_budget=budget)
        await admit_prepared_attempt(sessions, authority, first, fence)
        digest = "a" * 64
        siblings = [uuid.uuid4(), uuid.uuid4()]
        for sibling in siblings:
            await runs.reserve(counter, sibling, digest, Decimal("0.25"), budget.cap_usd)
        clock = 0.0

        async def advance(_delay):
            nonlocal clock
            clock += user_redis._RESERVATION_WAIT_SECONDS / 2
            if siblings:
                await runs.outcome(counter, siblings.pop(), digest, 1, Decimal("0.05"))

        monkeypatch.setattr(user_redis, "time", SimpleNamespace(monotonic=lambda: clock))
        monkeypatch.setattr(user_redis, "asyncio", SimpleNamespace(sleep=advance))
        with pytest.raises(RunReservationDenied):
            await runs.admit(counter, uuid.uuid4(), digest, Decimal("0.5"), budget.cap_usd)
        assert clock == 2 * user_redis._RESERVATION_WAIT_SECONDS


async def test_concurrent_run_calls_reserve_only_the_available_capacity(monkeypatch):
    """A run cannot overcommit its cap or charge monthly counters for refused calls."""
    from agentflow_core.budget.funder_admission import admit_prepared_attempt
    from tests.integration.test_durable_attempt_evidence import record

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        budget = _run_budget("0.50")
        calls = [await prepared(context, ceiling=Decimal("0.25"), run_budget=budget) for _ in range(6)]
        results = await asyncio.gather(
            *(admit_prepared_attempt(sessions, authority, call, fence) for call in calls), return_exceptions=True
        )
        assert sum(isinstance(result, RunReservationDenied) for result in results) == 4
        assert await _phases(sessions) == {"dispatchable": 2, "rejected": 4}
        runs = RunRedisCounter(authority.redis)
        counter = RunCounter(fence.shard, budget.run_id)
        assert (await runs.read(counter))[1:] == (0, Decimal("0.50"))
        assert (await authority.read(fence)).reserved_usd == Decimal("0.50")
        users = UserRedisCounter(authority.redis)
        assert (await users.read(UserCounter(fence.shard, fence.period_start, "qa")))[1:] == (0, Decimal("0.50"))
        for call, result in zip(calls, results, strict=True):
            if not isinstance(result, Exception):
                await record(call, amount=Decimal("0.10"))
        await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
        assert (await runs.read(counter))[1:] == (Decimal("0.20"), 0)
        await admit_prepared_attempt(
            sessions, authority, await prepared(context, ceiling=Decimal("0.30"), run_budget=budget), fence
        )
        assert (await runs.read(counter))[1:] == (Decimal("0.20"), Decimal("0.30"))


async def test_run_spend_is_rebuilt_from_the_ledger_and_counts_each_charge_exactly_once(monkeypatch):
    """Fails when a rebuild loses or repeats a charge, or a call in flight during a rebuild settles uncounted.

    The run counter has no ledger of its own, so the rebuilt projection must equal the live one.
    """
    from agentflow_core.budget.funder_admission import admit_prepared_attempt
    from agentflow_core.config import settings as config
    from agentflow_core.workers import funder_recovery_worker as worker
    from tests.integration.test_durable_attempt_evidence import record

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        budget = _run_budget("0.50")
        runs = RunRedisCounter(authority.redis)
        run = RunCounter(fence.shard, budget.run_id)
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(worker, "get_async_session", sessions)

        async def lose_and_rebuild() -> None:
            await authority.redis.delete(run.prefix + ":users")
            token = worker._authority.set(authority)
            try:
                assert await worker.reconcile_run_counters("budget-disposable", only_missing=True)
            finally:
                worker._authority.reset(token)

        settled, in_flight = [await prepared(context, ceiling=Decimal("0.25"), run_budget=budget) for _ in range(2)]
        for call in (settled, in_flight):
            await admit_prepared_attempt(sessions, authority, call, fence)
        await record(settled, amount=Decimal("0.10"))
        # The rebuild reads this charge from the ledger before its delivery reaches the counter.
        await lose_and_rebuild()
        assert (await runs.read(run))[1:] == (Decimal("0.10"), Decimal("0.25"))
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 1
        assert (await runs.read(run))[1:] == (Decimal("0.10"), Decimal("0.25"))

        await record(in_flight, amount=Decimal("0.25"))
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 1
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 0
        assert (await runs.read(run))[1:] == (Decimal("0.35"), 0)
        await lose_and_rebuild()
        assert (await runs.read(run))[1:] == (Decimal("0.35"), 0)
        with pytest.raises(RunReservationDenied, match="run_capacity"):
            await admit_prepared_attempt(sessions, authority, await prepared(context, run_budget=budget), fence)


async def test_run_and_monthly_caps_each_deny_when_tighter_with_distinct_errors(monkeypatch):
    """Fails when a run-cap denial is reported as a monthly budget, or a run cap masks the monthly one.

    Real dispatch accounting: the run cap is captured from the bound principal,
    and each denial happens before the provider SDK with a known no-spend outcome.
    """
    from agentflow_core.agent_chat_error_classifier import classify_agent_chat_error
    from agentflow_core.budget import funder_runtime
    from agentflow_core.config import settings as config
    from agentflow_core.context.tool_context import current_auth_principal
    from agentflow_core.context.usage import LLMUsageContext
    from tests.component.llm.test_litellm_service_core import _local_charge_plan
    from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
    from tests.fixtures.provider_prices import captured_chat_price_snapshot
    from tests.integration.test_durable_attempt_evidence import record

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

        async def dispatch(run_budget: RunBudget | None):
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
                    # Settled below by `record`, which reports the local-development billing scope.
                    charge_plan=replace(
                        _local_charge_plan("openai/gpt-5.4-mini"),
                        billing_scope_id="local-development",
                        credential_version_id="local-development",
                    ),
                    request_params={"messages": [{"role": "user", "content": "hello"}], "max_tokens": 125000},
                    context=LLMUsageContext(budget_context=context),
                )
            finally:
                current_auth_principal.reset(token)

        tight_run = _run_budget("0.25025")
        await record(await dispatch(tight_run), amount=Decimal("0.25"))
        with pytest.raises(RunBudgetReached) as run_denial:
            await dispatch(tight_run)
        assert str(run_denial.value.__cause__) == "run_capacity"
        assert str(run_denial.value) == (
            "The call's maximum cost exceeds the remaining run budget. No provider request was sent."
        )
        assert classify_agent_chat_error(exc=run_denial.value)["error_category"] == "run_budget"

        roomy_run = _run_budget("5")
        pending = await dispatch(roomy_run)
        with pytest.raises(BudgetLimitReached) as monthly_denial:
            await dispatch(roomy_run)
        assert str(monthly_denial.value.__cause__) == "user_capacity"

        runs = RunRedisCounter(authority.redis)
        assert (await runs.read(RunCounter(fence.shard, tight_run.run_id)))[1:] == (Decimal("0.25"), 0)
        assert await _phases(sessions) == {"settled": 1, "dispatchable": 1, "rejected": 2}
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 2
        assert (await runs.read(RunCounter(fence.shard, roomy_run.run_id)))[1:] == (0, Decimal("0.25025"))
        users = UserRedisCounter(authority.redis)
        assert (await users.read(UserCounter(fence.shard, fence.period_start, user_id)))[1:] == (
            Decimal("0.25"),
            Decimal("0.25025"),
        )

        # A monthly-only evaluation waits for a sibling's unused reservation.
        read = UserRedisCounter.read

        async def settle_sibling(self, counter):
            balance = await read(self, counter)
            await record(pending, amount=Decimal("0.05"))
            await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
            return balance

        with monkeypatch.context() as patch, run_admission_scope("evaluation"):
            patch.setattr(UserRedisCounter, "read", settle_sibling)
            assert await dispatch(None) is not None
        assert (await users.read(UserCounter(fence.shard, fence.period_start, user_id)))[1:] == (
            Decimal("0.30"),
            Decimal("0.25025"),
        )


async def test_evaluation_waits_for_workspace_reservation_before_dispatch(monkeypatch):
    from agentflow_core.budget.funder_admission import admit_prepared_attempt
    from tests.integration.test_durable_attempt_evidence import record

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        sibling = await prepared(context, ceiling=fence.cap_usd)
        await admit_prepared_attempt(sessions, authority, sibling, fence)
        waiting = await prepared(context, ceiling=Decimal("0.25"))
        read = authority.read

        async def settle_sibling(self, current):
            state = await read(current)
            await record(sibling, amount=Decimal("0.10"))
            await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
            return state

        with monkeypatch.context() as patch, run_admission_scope("evaluation"):
            patch.setattr(type(authority), "read", settle_sibling)
            await admit_prepared_attempt(sessions, authority, waiting, fence)
        state = await read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.10"), Decimal("0.25"), 1)


async def test_uncapped_call_is_admitted_on_monthly_caps_alone_without_a_run_projection(monkeypatch):
    """Fails when a call without a run cap is made to depend on run admission state.

    With a run projection lost after run exposure was recorded, a capped call
    must fail closed while an uncapped call is admitted exactly as before the
    run cap existed.
    """
    from agentflow_core.budget.funder_admission import admit_prepared_attempt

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
