"""Real dispatch accounting must reserve before returning provider permission."""

import asyncio
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
import sqlalchemy as sa

from config import settings as config
from framework.budget.funder_policy_changes import deliver_funder_policy_change, prepare_funder_policy_change_in_session
from framework.llm import litellm_service as llm
from framework.observability.usage_context import LLMUsageContext
from tests.component.llm.test_litellm_service_core import _local_charge_plan
from tests.integration.test_funder_recovery import recovery_stack
from tests.unit.framework.billing.test_provider_dispatch_attempt import _price_snapshot

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
def bedrock_profile_catalog():
    from framework.extensions.contributions import (
        extension_contribution_registry,
        register_extension_platform_model_policy,
    )
    from framework.llm.model_registry import ModelSpec

    previous = extension_contribution_registry.snapshot()
    register_extension_platform_model_policy(
        "qa-bedrock-profile",
        model_specs={
            "bedrock/us.anthropic.claude-sonnet-4-6": ModelSpec(
                name="QA Bedrock profile",
                context_window=1_000_000,
                provider="bedrock",
                cost_per_1k_tokens={"input": "0.0033", "output": "0.0165"},
                max_tokens=64_000,
                supports_tools=True,
                released_at="2026-02-17",
            )
        },
        platform_model_replacements={},
    )
    try:
        yield
    finally:
        extension_contribution_registry.restore(previous)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "model, responses, continuation",
    [
        ("openai/gpt-5.4-mini", False, False),
        ("bedrock/us.anthropic.claude-sonnet-4-6", False, False),
        ("openai/gpt-5.4-mini", True, False),
        ("openai/gpt-5.4-mini", True, True),
    ],
)
async def test_chat_service_checks_real_admission_before_provider_sdk(
    monkeypatch, stream, model, responses, continuation, bedrock_profile_catalog
):
    """Only model/credential setup and provider I/O are replaced, not admission."""
    from framework.budget import funder_runtime
    from tests.component.llm.test_litellm_service_core import _resolved_credentials

    class ProviderBoundaryReached(Exception):
        pass

    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        monkeypatch.setattr(llm, "resolve_tenant_model", AsyncMock(return_value=SimpleNamespace(model=model)))
        monkeypatch.setattr(
            llm,
            "_resolve_cached_litellm_credentials",
            AsyncMock(
                return_value=_resolved_credentials(
                    {"aws_region_name": "us-east-1"} if model.startswith("bedrock/") else {}
                )
            ),
        )

        async def capture_plan(**kwargs):
            if model.startswith("bedrock/"):
                from tests.unit.framework.billing.test_bedrock_rate_card_accounting import _card, _entry

                card = _card(
                    *(
                        replace(_entry(meter, price, routing_type="geo"), model=model.replace("/us.", "/"))
                        for meter, price in (
                            ("input_tokens", "3"),
                            ("output_tokens", "15"),
                            ("cached_input_tokens", "0.3"),
                        )
                    )
                )
                return llm.ProviderChargePlan(
                    installation_id="qa",
                    billing_scope_id="qa",
                    credential_version_id="qa",
                    provider="bedrock",
                    operation="chat_completion",
                    effective_at=kwargs["effective_at"],
                    request_dimensions=kwargs["request_dimensions"],
                    rate_card=card,
                )
            return replace(_local_charge_plan(model), request_dimensions=kwargs["request_dimensions"])

        monkeypatch.setattr(llm, "capture_provider_charge_plan", capture_plan)
        # Optional request-blob observability is not part of financial admission.
        monkeypatch.setattr(llm, "record_llm_request_snapshot", AsyncMock())
        provider = AsyncMock(side_effect=ProviderBoundaryReached("disposable provider boundary"))
        monkeypatch.setattr(llm.litellm, "aresponses" if responses else "acompletion", provider)
        async with sessions() as session:
            change = await prepare_funder_policy_change_in_session(
                session, previous=fence, cap_usd=Decimal("0"), actor="qa", reason="deny before SDK"
            )
            await session.commit()
        fence = await deliver_funder_policy_change(sessions, authority, change_id=change)
        service = llm.LiteLLMService()

        async def chat():
            create = service.create_response if responses else service.create_chat_completion
            return await create(
                messages=[
                    {"role": "system", "content": "Answer the user using the supplied conversation history."},
                    {"role": "assistant", "content": "The account discussed earlier is ExampleHQ."},
                    {"role": "user", "content": "hello"},
                ],
                model=model,
                temperature=1.0,
                stream=stream,
                max_tokens=100,
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "lookup_account",
                            "description": "Look up the account mentioned in the conversation.",
                            "parameters": {"type": "object", "properties": {"name": {"type": "string"}}},
                        },
                    }
                ],
                tenant_id="es268-disposable",
                context=LLMUsageContext(budget_context=context),
                response_metadata={"previous_response_id": "resp_previous"} if continuation else None,
            )

        with pytest.raises(llm.BudgetLimitReached):
            await chat()
        provider.assert_not_awaited()
        async with sessions() as session:
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence WHERE phase='rejected'"))
                == 1
            )
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM persistence_outbox WHERE handler='record_llm_usage'")
                )
                == 0
            )
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
        async with sessions() as session:
            change = await prepare_funder_policy_change_in_session(
                session,
                previous=fence,
                cap_usd=Decimal("0.10"),
                actor="qa",
                reason="request fits but full context does not",
            )
            await session.commit()
        fence = await deliver_funder_policy_change(sessions, authority, change_id=change)
        with pytest.raises(ProviderBoundaryReached):
            await chat()
        provider.assert_awaited_once()
        state = await authority.read(fence)
        assert Decimal(0) < state.reserved_usd < Decimal("0.10")
        async with sessions() as session:
            evidence = await session.scalar(
                sa.text("SELECT evidence FROM provider_attempt_evidence WHERE phase != 'rejected'")
            )
        captured = evidence["dispatch_evidence"]
        assert captured["price_snapshot"]["conservative"] is False
        if responses:
            assert "messages" not in provider.await_args.kwargs
            assert "input" in provider.await_args.kwargs
        if continuation:
            assert provider.await_args.kwargs["previous_response_id"] == "resp_previous"
            assert "ExampleHQ" not in str(provider.await_args.kwargs["input"])
        assert captured["reservation_estimate"]["input_tokens"] == llm.litellm.token_counter(
            model=model,
            messages=[
                {"role": "system", "content": "Answer the user using the supplied conversation history."},
                {"role": "assistant", "content": "The account discussed earlier is ExampleHQ."},
                {"role": "user", "content": "hello"},
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "lookup_account",
                        "description": "Look up the account mentioned in the conversation.",
                        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}},
                    },
                }
            ],
            tool_choice=provider.await_args.kwargs.get("tool_choice"),
            use_default_image_token_count=True,
        )

        # Both SDK surfaces must keep dispatching and reserving above the cap
        # when the rollout switch is disabled, including streamed continuations.
        async with sessions() as session:
            change = await prepare_funder_policy_change_in_session(
                session, previous=fence, cap_usd=Decimal("0"), actor="qa", reason="unenforced over-cap dispatch"
            )
            await session.commit()
        fence = await deliver_funder_policy_change(sessions, authority, change_id=change)
        monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", False)
        with pytest.raises(ProviderBoundaryReached):
            await chat()
        assert provider.await_count == 2
        assert (await authority.read(fence)).reserved_usd == state.reserved_usd * 2
        async with sessions() as session:
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence WHERE phase='rejected'"))
                == 1
            )


async def test_budget_enforced_anthropic_prewarm_is_admitted_to_the_provider(monkeypatch):
    """The endpoint's ``max_tokens=0`` cache warm passes real admission instead of being refused."""
    from app.endpoints.execution import prewarm_agent_cache
    from framework.budget import funder_runtime
    from framework.context.tool_context import set_tenant_context
    from framework.utils.async_tasks import drain_background_tasks
    from tests.component.llm.test_litellm_service_core import _resolved_credentials
    from tests.unit.endpoints.test_prewarm_cache import _FakeAgent, _patch_prewarm_dependencies

    model = "anthropic/claude-opus-4-8"
    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    async with recovery_stack(monkeypatch) as (sessions, _, context, _, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        monkeypatch.setattr(llm, "resolve_tenant_model", AsyncMock(return_value=SimpleNamespace(model=model)))
        monkeypatch.setattr(
            llm, "_resolve_cached_litellm_credentials", AsyncMock(return_value=_resolved_credentials({}))
        )

        async def capture_plan(**kwargs):
            return replace(_local_charge_plan(model), request_dimensions=kwargs["request_dimensions"])

        monkeypatch.setattr(llm, "capture_provider_charge_plan", capture_plan)
        monkeypatch.setattr(llm, "record_llm_request_snapshot", AsyncMock())
        provider = AsyncMock(side_effect=RuntimeError("disposable provider boundary"))
        monkeypatch.setattr(llm.litellm, "acompletion", provider)
        agent = _FakeAgent(model)
        agent.llm_service = llm.LiteLLMService()
        _patch_prewarm_dependencies(monkeypatch, agent)
        set_tenant_context("es268-disposable")
        user = SimpleNamespace(tenant_name="es268-disposable", user_id="qa", runtime_budget_context=context)

        assert await prewarm_agent_cache(id="agent-db-id", current_user=user, credentials=None) == {
            "status": "scheduled",
            "model": model,
        }
        await drain_background_tasks()

        provider.assert_awaited_once()
        assert provider.await_args.kwargs["max_tokens"] == 0
        async with sessions() as session:
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence WHERE phase='rejected'"))
                == 0
            )


async def test_enabled_dispatch_requires_tenant_before_any_accounting_or_provider_call(monkeypatch):
    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    with pytest.raises(llm.BudgetEnforcementUnavailable, match="requires a tenant"):
        await llm.arm_provider_dispatch_accounting(
            tenant_id=None,
            model="openai/gpt-5.4-mini",
            usage_event_key=uuid.uuid4().hex,
            budget_reservations=None,
        )


@pytest.mark.parametrize("token_result", [0, RuntimeError("local tokenizer failed")])
@pytest.mark.parametrize("enforce", [False, True])
async def test_failed_input_estimate_never_creates_attempt_or_hold(monkeypatch, token_result, enforce):
    from framework.budget import funder_runtime

    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", enforce)
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime, "_authority", authority)

        def count(**_):
            if isinstance(token_result, Exception):
                raise token_result
            return token_result

        monkeypatch.setattr(llm.litellm, "token_counter", count)
        with pytest.raises(
            llm.BudgetEnforcementUnavailable,
            match=(
                "could not estimate request input tokens"
                if isinstance(token_result, Exception)
                else "positive input token estimate"
            ),
        ):
            await llm.arm_provider_dispatch_accounting(
                tenant_id="es268-disposable",
                model="openai/gpt-5.4-mini",
                usage_event_key=uuid.uuid4().hex,
                budget_reservations=None,
                price_snapshot=_price_snapshot(),
                charge_plan=_local_charge_plan("openai/gpt-5.4-mini"),
                context=LLMUsageContext(budget_context=context),
                request_params={"messages": [{"role": "user", "content": "hello"}], "max_tokens": 100},
            )
        assert (await authority.read(fence)).reserved_usd == 0
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 0


async def test_dispatch_gate_denies_then_allows_after_cap_increase_without_resetting_hold(monkeypatch):
    from framework.budget import funder_runtime

    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        async with sessions() as session:
            change = await prepare_funder_policy_change_in_session(
                session, previous=fence, cap_usd=Decimal("0.30"), actor="qa", reason="near-limit fixture"
            )
            await session.commit()
        fence = await deliver_funder_policy_change(sessions, authority, change_id=change)

        async def dispatch():
            return await llm.arm_provider_dispatch_accounting(
                tenant_id="es268-disposable",
                model="openai/gpt-5.4-mini",
                usage_event_key=uuid.uuid4().hex,
                budget_reservations=None,
                price_snapshot=_price_snapshot(),
                charge_plan=_local_charge_plan("openai/gpt-5.4-mini"),
                request_params={"messages": [{"role": "user", "content": "hello"}], "max_tokens": 125000},
                context=LLMUsageContext(budget_context=context),
            )

        first = await dispatch()
        assert first is not None
        with pytest.raises(llm.BudgetLimitReached):
            await dispatch()
        assert (await authority.read(fence)).reserved_usd == Decimal("0.25025")
        async with sessions() as session:
            phases = dict(
                (
                    await session.execute(
                        sa.text("SELECT phase,count(*) FROM provider_attempt_evidence GROUP BY phase")
                    )
                ).all()
            )
            assert phases == {"dispatchable": 1, "rejected": 1}
            change = await prepare_funder_policy_change_in_session(
                session, previous=fence, cap_usd=Decimal("0.60"), actor="qa", reason="raise budget"
            )
            await session.commit()
        fence = await deliver_funder_policy_change(sessions, authority, change_id=change)
        assert await dispatch() is not None
        assert (await authority.read(fence)).reserved_usd == Decimal("0.50050")


async def test_enabled_dispatch_does_not_fall_back_when_runtime_authority_is_missing(monkeypatch):
    from framework.budget import funder_runtime

    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    async with recovery_stack(monkeypatch) as (sessions, _, context, _, _):
        monkeypatch.setattr(funder_runtime, "_authority", None)
        with pytest.raises(llm.BudgetEnforcementUnavailable):
            await llm.arm_provider_dispatch_accounting(
                tenant_id="es268-disposable",
                model="openai/gpt-5.4-mini",
                usage_event_key=uuid.uuid4().hex,
                budget_reservations=None,
                price_snapshot=_price_snapshot(),
                charge_plan=_local_charge_plan("openai/gpt-5.4-mini"),
                context=LLMUsageContext(budget_context=context),
            )
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 0


async def test_concurrent_pooled_chats_share_one_cap_without_blocking_independent_account(monkeypatch):
    from framework.budget import funder_runtime
    from framework.budget.context import BudgetSubject
    from framework.budget.funder_rebuild import initialize_funder
    from framework.budget.identity import canonical_budget_subject_key

    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    async with recovery_stack(monkeypatch) as (sessions, _, independent, independent_fence, authority):
        monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)
        hq = BudgetSubject(provider="xplor", subjectType="hq_pool", subjectId=uuid.uuid4().hex)
        pooled = [
            independent.model_copy(
                update={
                    "funder_subject": hq,
                    "attribution_subject": BudgetSubject(
                        provider="xplor", subjectType="account", subjectId=uuid.uuid4().hex
                    ),
                }
            )
            for _ in range(8)
        ]
        pool_fence = replace(
            independent_fence,
            subject_key=canonical_budget_subject_key(pooled[0]),
            generation=uuid.uuid4(),
            cap_usd=Decimal("0.50050"),
        )
        await initialize_funder(sessions, authority, pool_fence, actor="qa", reason="two-request shared pool")
        try:
            monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
            monkeypatch.setattr(funder_runtime, "_authority", authority)

            async def dispatch(context):
                try:
                    attempt = await llm.arm_provider_dispatch_accounting(
                        tenant_id="es268-disposable",
                        model="openai/gpt-5.4-mini",
                        usage_event_key=uuid.uuid4().hex,
                        budget_reservations=None,
                        price_snapshot=_price_snapshot(),
                        charge_plan=_local_charge_plan("openai/gpt-5.4-mini"),
                        request_params={"messages": [{"role": "user", "content": "hello"}], "max_tokens": 125000},
                        context=LLMUsageContext(budget_context=context),
                    )
                    assert attempt is not None
                    return "allowed"
                except llm.BudgetLimitReached:
                    return "denied"

            outcomes = await asyncio.gather(*(dispatch(context) for context in pooled), dispatch(independent))
            assert outcomes[:-1].count("allowed") == 2
            assert outcomes[:-1].count("denied") == 6
            assert outcomes[-1] == "allowed"
            assert (await authority.read(pool_fence)).reserved_usd == Decimal("0.50050")
            assert (await authority.read(independent_fence)).reserved_usd == Decimal("0.25025")
            async with sessions() as session:
                assert (
                    await session.scalar(
                        sa.text("SELECT count(*) FROM provider_attempt_evidence WHERE phase='dispatchable'")
                    )
                    == 3
                )
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=f"{pool_fence.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)
