"""Non-enforcing rollout still records real holds, outcomes and recovery evidence."""

import asyncio
from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
import uuid

import pytest
import sqlalchemy as sa

from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.budget.funder_admission import admit_prepared_attempt, claim_unenforced_attempt
from framework.budget.funder_authority import AuthorityConflict, AuthorityUnavailable
from framework.budget.funder_delivery import deliver_funder_events
from framework.budget.funder_policy_changes import deliver_funder_policy_change, prepare_funder_policy_change_in_session
from framework.budget.funder_rebuild import rebuild_funder
from tests.integration.test_durable_attempt_evidence import insert_llm_usage_event_in_session, record
from tests.integration.test_funder_admission import prepared
from tests.integration.test_funder_recovery import expire_operator_lease, recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("lost_reply", [False, True])
async def test_unenforced_chat_reserves_and_settles_exactly_once(monkeypatch, lost_reply):
    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        attempt = await prepared(context)
        reserve = authority.reserve

        async def reserve_once(*args, **kwargs):
            assert database.pool.checkedout() == 0
            result = await reserve(*args, **kwargs)
            if lost_reply:
                raise AuthorityUnavailable("lost reserve response")
            return result

        monkeypatch.setattr(authority, "reserve", reserve_once)
        await admit_prepared_attempt(sessions, authority, attempt, fence, enforce=False)
        assert (await authority.read(fence)).reserved_usd == Decimal("1")
        with pytest.raises(AuthorityConflict):
            await admit_prepared_attempt(sessions, authority, attempt, fence, enforce=False)
        await record(attempt)
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 0
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 0, 0)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "settled"
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM provider_attempt_transitions WHERE phase='rejected'")
                )
                == 0
            )


async def test_unenforced_budget_failure_dispatches_and_rebuild_retains_charge(monkeypatch):
    from framework.budget import funder_admission

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        logger = MagicMock()
        monkeypatch.setattr(funder_admission, "logger", logger)
        attempt = await prepared(context)
        await authority.redis.delete(fence.state_key)
        assert await admit_prepared_attempt(sessions, authority, attempt, fence, enforce=False) is False
        events = [call.kwargs["event"] for call in logger.method_calls]
        assert "chat_budget_accounting_unavailable" in events
        assert "chat_budget_reservation_recorded" not in events
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "dispatchable"
            assert await session.scalar(sa.text("SELECT reconciled_at IS NULL FROM funder_authorities"))
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_attempt_bindings")) == 1
        await record(attempt)
        await expire_operator_lease(sessions)
        target = await rebuild_funder(sessions, authority, fence, actor="qa", reason="unenforced budget recovery")
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd) == (Decimal("0.25"), 0)


async def test_user_denial_does_not_skip_redis_when_unenforced(monkeypatch):
    async with recovery_stack(monkeypatch, user_cap=Decimal("0.01")) as (sessions, _, context, fence, authority):
        attempt = await prepared(context)
        await admit_prepared_attempt(sessions, authority, attempt, fence, enforce=False)
        assert (await authority.read(fence)).reserved_usd == Decimal("1")
        await record(attempt)
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
        assert (await authority.read(fence)).settled_usd == Decimal("0.25")


@pytest.mark.parametrize("operation", ["chat_completion", "responses_api"])
async def test_over_cap_accounting_then_enforce_and_raise_cap_without_rebuild(monkeypatch, operation):
    from config import settings as config
    from framework.budget import funder_admission, funder_runtime
    from framework.llm import litellm_service as llm
    from framework.observability.usage_context import LLMUsageContext
    from tests.component.llm.test_litellm_service_core import _local_charge_plan
    from tests.unit.framework.billing.test_provider_dispatch_attempt import _price_snapshot

    # The disposable authority belongs to the test shard, regardless of the runner's environment.
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        logger = MagicMock()
        monkeypatch.setattr(funder_admission, "logger", logger)
        dispatch_logger = MagicMock()
        monkeypatch.setattr(llm, "logger", dispatch_logger)
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)

        async def dispatch(enforce):
            monkeypatch.setattr(llm.config_settings, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", enforce)
            return await llm.arm_provider_dispatch_accounting(
                tenant_id="es268-disposable",
                model="openai/gpt-5.4-mini",
                usage_event_key=uuid.uuid4().hex,
                budget_reservations=None,
                operation=operation,
                charge_plan=replace(
                    _local_charge_plan("openai/gpt-5.4-mini"),
                    billing_scope_id="local-development",
                    credential_version_id="local-development",
                ),
                price_snapshot=_price_snapshot(),
                request_params={"messages": [{"role": "user", "content": "hello"}], "max_output_tokens": 500000},
                context=LLMUsageContext(budget_context=context),
            )

        async def change_cap(previous, cap):
            async with sessions() as session:
                change = await prepare_funder_policy_change_in_session(
                    session, previous=previous, cap_usd=Decimal(cap), actor="qa", reason="rollout toggle proof"
                )
                await session.commit()
            return await deliver_funder_policy_change(sessions, authority, change_id=change)

        fence = await change_cap(fence, "0.10")
        async with sessions() as session:
            baseline = (
                await session.execute(
                    sa.text("SELECT generation, status, legacy_dirty, reconciled_at FROM funder_authorities")
                )
            ).one()
            rebuilds = await session.scalar(sa.text("SELECT count(*) FROM funder_rebuild_runs"))
        for expected in (Decimal("0.25"), Decimal("0.50")):
            attempt = await dispatch(False)
            assert (await authority.read(fence)).reserved_usd == Decimal("1.00025")
            await record(attempt)
            # Settlement applied the charge itself; the delivery lane has nothing left.
            state = await authority.read(fence)
            assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (expected, 0, 0)
            assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 0
        async with sessions() as session:
            assert (
                await session.execute(
                    sa.text("SELECT generation, status, legacy_dirty, reconciled_at FROM funder_authorities")
                )
            ).one() == baseline
        with pytest.raises(llm.BudgetLimitReached):
            await dispatch(True)
        fence = await change_cap(fence, "2")
        resumed = await dispatch(True)
        await record(resumed)
        await deliver_funder_events(sessions, authority, tenant_id=resumed.tenant_id)
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.75"), 0, 0)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_rebuild_runs")) == rebuilds
        events = [call.kwargs for call in logger.method_calls]
        assert sum(event["event"] == "chat_budget_reservation_recorded" for event in events) == 2
        assert (
            sum(
                event["event"] == "chat_budget_would_block" and event["data"]["reason"] == "capacity"
                for event in events
            )
            == 2
        )
        assert not any(event["event"] == "chat_budget_accounting_unavailable" for event in events)
        permitted = [
            c.kwargs["data"]
            for c in dispatch_logger.method_calls
            if c.kwargs["event"] == "chat_budget_dispatch_permitted"
        ]
        assert len(permitted) == 3
        assert all(e["redis_reservation_recorded"] is True for e in permitted)
        assert all(e["accounting_recovery_required"] is False for e in permitted)


async def test_unbound_dispatch_fences_ready_authority_and_claims_only_once(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await prepared(context)
        results = await asyncio.gather(
            claim_unenforced_attempt(sessions, attempt),
            claim_unenforced_attempt(sessions, attempt),
            return_exceptions=True,
        )
        assert sum(result is None for result in results) == 1
        assert sum(isinstance(result, AuthorityConflict) for result in results) == 1
        async with sessions() as session:
            row = (
                await session.execute(
                    sa.text("SELECT track_legacy, legacy_dirty, status, reconciled_at FROM funder_authorities")
                )
            ).one()
            assert tuple(row) == (True, True, "rebuilding", None)
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "dispatchable"
        await record(attempt)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "settled"
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM persistence_outbox WHERE handler='record_llm_usage'")
                )
                == 1
            )
            payload = await session.scalar(
                sa.text("SELECT payload FROM persistence_outbox WHERE handler='record_llm_usage'")
            )
            await insert_llm_usage_event_in_session(session, LlmUsageOutboxPayload.decode(payload))
            await session.commit()
        await expire_operator_lease(sessions)
        target = await rebuild_funder(sessions, authority, fence, actor="qa", reason="unbound rollout charge")
        assert (await authority.read(target)).settled_usd == Decimal("0.25")


@pytest.mark.parametrize("enforce", [False, True])
@pytest.mark.parametrize("operation", ["chat_completion", "responses_api", "embedding"])
async def test_chat_dispatch_boundary_honors_switch_for_missing_authority(monkeypatch, enforce, operation):
    from framework.budget import funder_admission, funder_runtime
    from framework.llm import litellm_service as llm
    from framework.observability.usage_context import LLMUsageContext
    from tests.component.llm.test_litellm_service_core import _local_charge_plan
    from tests.unit.framework.billing.test_provider_dispatch_attempt import _price_snapshot

    async with recovery_stack(monkeypatch) as (sessions, _, context, _, authority):
        logger = MagicMock()
        dispatch_logger = MagicMock()
        monkeypatch.setattr(funder_admission, "logger", logger)
        monkeypatch.setattr(llm, "logger", dispatch_logger)
        monkeypatch.setattr(llm.config_settings, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", enforce)
        monkeypatch.setattr(llm.config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "")
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        from framework.budget import funder_first_use

        monkeypatch.setattr(
            funder_first_use,
            "ensure_runtime_fence",
            AsyncMock(side_effect=funder_runtime.AuthorityNotEnrolled("not enrolled")),
        )
        kwargs = {
            "tenant_id": "es268-disposable",
            "model": "openai/gpt-5.4-mini",
            "usage_event_key": uuid.uuid4().hex,
            "budget_reservations": None,
            "price_snapshot": _price_snapshot(),
            "charge_plan": replace(
                _local_charge_plan("openai/gpt-5.4-mini"),
                billing_scope_id="local-development",
                credential_version_id="local-development",
            ),
            "context": LLMUsageContext(budget_context=context),
            "operation": operation,
        }
        if enforce or operation == "embedding":
            with pytest.raises(llm.BudgetEnforcementUnavailable, match="not enrolled"):
                await llm.arm_provider_dispatch_accounting(**kwargs)
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 0
        else:
            attempt = await llm.arm_provider_dispatch_accounting(**kwargs)
            assert attempt is not None
            assert logger.warning.call_args.kwargs["event"] == "chat_budget_would_block"
            assert logger.warning.call_args.kwargs["data"]["reason"] == "not enrolled"
            await record(attempt)
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "settled"
        events = {call.kwargs["event"]: call.kwargs["data"] for call in dispatch_logger.method_calls}
        expected_enforced = enforce or operation == "embedding"
        result_event = "chat_budget_admission_blocked" if expected_enforced else "chat_budget_dispatch_permitted"
        for event in ("chat_budget_admission_started", result_event):
            assert events[event]["chat_budget_enforcement_enabled"] is enforce
            assert events[event]["enforced"] is expected_enforced
            assert events[event]["usage_event_key"] == kwargs["usage_event_key"]
            assert events[event]["tenant_id"] == "es268-disposable"
        if expected_enforced:
            assert "chat_budget_dispatch_permitted" not in events
        else:
            assert "chat_budget_admission_blocked" not in events
            assert events[result_event]["redis_reservation_recorded"] is False
            assert events[result_event]["accounting_recovery_required"] is True


async def test_zero_priced_chat_binds_without_forcing_authority_rebuild(monkeypatch):
    from config import settings as config
    from framework.budget import funder_runtime
    from framework.llm import litellm_service as llm
    from framework.observability.usage_context import LLMUsageContext
    from tests.component.llm.test_litellm_service_core import _local_charge_plan
    from tests.unit.framework.billing.test_provider_dispatch_attempt import _price_snapshot

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)
        monkeypatch.setattr(llm.config_settings, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", False)
        free = _price_snapshot()
        free = replace(free, rates=tuple(replace(rate, unit_price=Decimal(0)) for rate in free.rates))
        async with sessions() as session:
            baseline = (
                await session.execute(sa.text("SELECT generation, status, legacy_dirty FROM funder_authorities"))
            ).one()

        attempt = await llm.arm_provider_dispatch_accounting(
            tenant_id="es268-disposable",
            model="openai/gpt-5.4-mini",
            usage_event_key=uuid.uuid4().hex,
            budget_reservations=None,
            operation="chat_completion",
            charge_plan=replace(
                _local_charge_plan("openai/gpt-5.4-mini"),
                billing_scope_id="local-development",
                credential_version_id="local-development",
            ),
            price_snapshot=free,
            request_params={"messages": [{"role": "user", "content": "hello"}], "max_output_tokens": 500},
            context=LLMUsageContext(budget_context=context),
        )

        state = await authority.read(fence)
        assert (state.reserved_usd, state.active_attempts) == (0, 1)
        async with sessions() as session:
            assert (
                await session.execute(sa.text("SELECT generation, status, legacy_dirty FROM funder_authorities"))
            ).one() == baseline
            assert await session.scalar(
                sa.text("SELECT ceiling_usd FROM funder_attempt_bindings WHERE attempt_id=:id"),
                {"id": uuid.UUID(attempt.attempt_id)},
            ) == Decimal(0)
        await record(attempt)
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 0, 0)
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 0


async def test_xai_responses_turn_binds_a_catalog_estimate_without_forcing_authority_rebuild(monkeypatch):
    from config import settings as config
    from framework.budget import funder_runtime
    from framework.llm import litellm_service as llm
    from framework.observability.usage_context import LLMUsageContext
    from tests.component.llm.test_litellm_service_core import _local_charge_plan

    model = "xai/grok-4-1-fast-non-reasoning"
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)
        monkeypatch.setattr(llm.config_settings, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", False)
        async with sessions() as session:
            baseline = (
                await session.execute(sa.text("SELECT generation, status, legacy_dirty FROM funder_authorities"))
            ).one()

        # MainAgent dispatches xAI through the Responses API; the receipt-priced
        # plan has no rate card, so the hold comes from the catalog estimate.
        attempt = await llm.arm_provider_dispatch_accounting(
            tenant_id="es268-disposable",
            model=model,
            usage_event_key=uuid.uuid4().hex,
            budget_reservations=None,
            operation="responses_api",
            charge_plan=replace(
                _local_charge_plan(model),
                billing_scope_id="local-development",
                credential_version_id="local-development",
                request_dimensions={"service_tier": "default"},
            ),
            price_snapshot=None,
            request_params={"messages": [{"role": "user", "content": "hello"}], "max_output_tokens": 500},
            context=LLMUsageContext(budget_context=context),
        )

        state = await authority.read(fence)
        assert state.active_attempts == 1 and state.reserved_usd > 0
        async with sessions() as session:
            assert (
                await session.execute(sa.text("SELECT generation, status, legacy_dirty FROM funder_authorities"))
            ).one() == baseline
            assert (
                await session.scalar(
                    sa.text("SELECT ceiling_usd FROM funder_attempt_bindings WHERE attempt_id=:id"),
                    {"id": uuid.UUID(attempt.attempt_id)},
                )
                == state.reserved_usd
            )


async def test_unestimated_chat_keeps_enforced_dispatch_flowing_for_the_tenant(monkeypatch):
    """Audit D1: with enforcement off, a chat admission cannot estimate (here a provider-native tool)
    dispatched unbound and moved the tenant's funder authority to rebuilding, refusing every enforced
    dispatch until recovery rebuilt it. It must bind to the healthy authority and settle through it."""
    from config import settings as config
    from framework.budget import funder_runtime
    from framework.llm import litellm_service as llm
    from framework.observability.usage_context import LLMUsageContext
    from tests.component.llm.test_litellm_service_core import _local_charge_plan

    model = "openai/gpt-5.4-mini"
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)

        async def dispatch(enforce, **params):
            monkeypatch.setattr(llm.config_settings, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", enforce)
            return await llm.arm_provider_dispatch_accounting(
                tenant_id="es268-disposable",
                model=model,
                usage_event_key=uuid.uuid4().hex,
                budget_reservations=None,
                operation="chat_completion",
                charge_plan=replace(
                    _local_charge_plan(model),
                    billing_scope_id="local-development",
                    credential_version_id="local-development",
                    request_dimensions={"service_tier": "default"},
                ),
                price_snapshot=None,
                request_params={"messages": [{"role": "user", "content": "hello"}], "max_output_tokens": 500, **params},
                context=LLMUsageContext(budget_context=context),
            )

        async def authority_row():
            async with sessions() as session:
                return tuple(
                    (
                        await session.execute(
                            sa.text("SELECT generation, status, legacy_dirty, reconciled_at FROM funder_authorities")
                        )
                    ).one()
                )

        baseline = await authority_row()
        unestimated = await dispatch(False, tools=[{"type": "web_search"}])
        assert await authority_row() == baseline
        enforced = await dispatch(True)
        async with sessions() as session:
            holds = dict(
                (await session.execute(sa.text("SELECT attempt_id, ceiling_usd FROM funder_attempt_bindings"))).all()
            )
        state = await authority.read(fence)
        # The unestimated chat holds no invented estimate; the enforced chat is admitted on its own estimate.
        assert holds[uuid.UUID(unestimated.attempt_id)] == 0
        assert (state.reserved_usd, state.active_attempts) == (holds[uuid.UUID(enforced.attempt_id)], 2)
        assert state.reserved_usd > 0
        await record(unestimated)
        await record(enforced)
        # Settlement applied both charges itself; the delivery lane has nothing left.
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.50"), 0, 0)
        assert await deliver_funder_events(sessions, authority, tenant_id=unestimated.tenant_id) == 0
        assert await authority_row() == baseline
