"""Real dispatch accounting must reserve before returning provider permission."""

import asyncio
from dataclasses import replace
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import httpx
import pytest
import sqlalchemy as sa

from config import settings as config
from framework.budget.errors import BudgetLimitReached
from framework.budget.funder_policy_changes import deliver_funder_policy_change, prepare_funder_policy_change_in_session
from framework.context.usage import LLMUsageContext
from framework.llm import litellm_service as llm, model_dispatch
from framework.llm.billing import dispatch_admission
from framework.llm.billing.provider_charge_plan import ProviderChargePlan
from framework.llm.providers import litellm_transport
from tests.component.llm.test_litellm_service_core import _local_charge_plan
from tests.fixtures.provider_prices import captured_chat_price_snapshot
from tests.integration.test_funder_recovery import recovery_stack
from tests.utils.principal_fakes import human_principal

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
def bedrock_profile_catalog():
    from framework.extensions.contributions import (
        extension_contribution_registry,
        register_platform_model_policy,
    )
    from framework.llm.model_registry import ModelSpec

    previous = extension_contribution_registry.snapshot()
    register_platform_model_policy(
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
    "model, responses",
    [
        ("openai/gpt-5.4-mini", False),
        ("bedrock/us.anthropic.claude-sonnet-4-6", False),
        ("openai/gpt-5.4-mini", True),
    ],
)
async def test_chat_service_checks_real_admission_before_provider_sdk(
    monkeypatch, stream, model, responses, bedrock_profile_catalog
):
    """Only model/credential setup and provider I/O are replaced, not admission."""
    from framework.budget import funder_runtime
    from tests.component.llm.test_litellm_service_core import _resolved_credentials

    class ProviderBoundaryReached(Exception):
        pass

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        monkeypatch.setattr(
            model_dispatch,
            "resolve_tenant_model",
            AsyncMock(return_value=SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform"))),
        )
        monkeypatch.setattr(
            model_dispatch,
            "resolve_tenant_litellm_credentials",
            AsyncMock(
                return_value=_resolved_credentials(
                    {"aws_region_name": "us-east-1", "api_key": "qa-local-fixture"}
                    if model.startswith("bedrock/")
                    else {}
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
                return ProviderChargePlan(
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

        monkeypatch.setattr("framework.llm.billing.provider_charge_plan.capture_provider_charge_plan", capture_plan)
        # Optional request-blob observability is not part of financial admission.
        monkeypatch.setattr("framework.request_capture.record_llm_request_snapshot", AsyncMock())
        provider = AsyncMock(side_effect=ProviderBoundaryReached("disposable provider boundary"))
        if model.startswith("bedrock/"):
            monkeypatch.setattr(httpx.AsyncClient, "send", provider)
        else:
            monkeypatch.setattr(litellm_transport.litellm, "aresponses" if responses else "acompletion", provider)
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
                tenant_id="budget-disposable",
                context=LLMUsageContext(budget_context=context),
            )

        with pytest.raises(BudgetLimitReached):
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
        assert captured["reservation_estimate"]["input_tokens"] == litellm_transport.litellm.token_counter(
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


async def test_budget_enforced_anthropic_prewarm_is_admitted_to_the_provider(monkeypatch):
    """The endpoint's ``max_tokens=0`` cache warm passes real admission instead of being refused."""
    from app.agent_prewarm import prewarm_agent_cache
    from framework.budget import funder_runtime
    from framework.context.tool_context import set_tenant_context
    from framework.utils.async_tasks import drain_background_tasks
    from tests.component.llm.test_litellm_service_core import _resolved_credentials
    from tests.unit.endpoints.test_prewarm_cache import _FakeAgent, _patch_prewarm_dependencies

    model = "anthropic/claude-opus-4-8"
    async with recovery_stack(monkeypatch) as (sessions, _, context, _, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        monkeypatch.setattr(
            model_dispatch,
            "resolve_tenant_model",
            AsyncMock(return_value=SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform"))),
        )
        monkeypatch.setattr(
            model_dispatch,
            "resolve_tenant_litellm_credentials",
            AsyncMock(return_value=_resolved_credentials({"api_key": "qa-local-fixture"})),
        )

        async def capture_plan(**kwargs):
            return replace(_local_charge_plan(model), request_dimensions=kwargs["request_dimensions"])

        monkeypatch.setattr("framework.llm.billing.provider_charge_plan.capture_provider_charge_plan", capture_plan)
        monkeypatch.setattr("framework.request_capture.record_llm_request_snapshot", AsyncMock())
        provider = AsyncMock(side_effect=RuntimeError("disposable provider boundary"))
        monkeypatch.setattr(httpx.AsyncClient, "send", provider)
        agent = _FakeAgent(model)
        agent.llm_service = llm.LiteLLMService()
        _patch_prewarm_dependencies(monkeypatch, agent)
        set_tenant_context("budget-disposable")
        # A real principal: the prewarm binds it as the request's auth principal, and dispatch reads its
        # derived fields (such as ``principal_kind``), which a field-only namespace does not carry.
        user = human_principal(subject="qa", tenant_name="budget-disposable", runtime_budget_context=context)

        assert await prewarm_agent_cache(id="agent-db-id", current_user=user, credentials=None) == {
            "status": "scheduled",
            "model": model,
        }
        await drain_background_tasks()

        provider.assert_awaited_once()
        assert json.loads(provider.await_args.args[0].content)["max_tokens"] == 0
        async with sessions() as session:
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence WHERE phase='rejected'"))
                == 0
            )


async def test_enabled_dispatch_requires_tenant_before_any_accounting_or_provider_call(monkeypatch):
    with pytest.raises(llm.BudgetEnforcementUnavailable, match="requires a tenant"):
        await dispatch_admission.arm_provider_dispatch_accounting(
            tenant_id=None,
            model="openai/gpt-5.4-mini",
            usage_event_key=uuid.uuid4().hex,
        )


@pytest.mark.parametrize("token_result", [0, RuntimeError("local tokenizer failed")])
async def test_failed_input_estimate_never_creates_attempt_or_hold(monkeypatch, token_result):
    from framework.budget import funder_runtime

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)

        def count(**_):
            if isinstance(token_result, Exception):
                raise token_result
            return token_result

        monkeypatch.setattr(litellm_transport.litellm, "token_counter", count)
        with pytest.raises(llm.BudgetEnforcementUnavailable, match="could not estimate request input tokens"):
            await dispatch_admission.arm_provider_dispatch_accounting(
                tenant_id="budget-disposable",
                model="openai/gpt-5.4-mini",
                usage_event_key=uuid.uuid4().hex,
                price_snapshot=captured_chat_price_snapshot(),
                charge_plan=_local_charge_plan("openai/gpt-5.4-mini"),
                context=LLMUsageContext(budget_context=context),
                request_params={"messages": [{"role": "user", "content": "hello"}], "max_tokens": 100},
            )
        assert (await authority.read(fence)).reserved_usd == 0
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 0


async def test_dispatch_gate_denies_then_allows_after_cap_increase_without_resetting_hold(monkeypatch):
    from framework.budget import funder_runtime

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        async with sessions() as session:
            change = await prepare_funder_policy_change_in_session(
                session, previous=fence, cap_usd=Decimal("0.30"), actor="qa", reason="near-limit fixture"
            )
            await session.commit()
        fence = await deliver_funder_policy_change(sessions, authority, change_id=change)

        async def dispatch():
            return await dispatch_admission.arm_provider_dispatch_accounting(
                tenant_id="budget-disposable",
                model="openai/gpt-5.4-mini",
                usage_event_key=uuid.uuid4().hex,
                price_snapshot=captured_chat_price_snapshot(),
                charge_plan=_local_charge_plan("openai/gpt-5.4-mini"),
                request_params={"messages": [{"role": "user", "content": "hello"}], "max_tokens": 125000},
                context=LLMUsageContext(budget_context=context),
            )

        first = await dispatch()
        assert first is not None
        with pytest.raises(BudgetLimitReached):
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

    async with recovery_stack(monkeypatch) as (sessions, _, context, _, _):
        monkeypatch.setattr(funder_runtime.funder_runtime, "authority", None)
        with pytest.raises(llm.BudgetEnforcementUnavailable):
            await dispatch_admission.arm_provider_dispatch_accounting(
                tenant_id="budget-disposable",
                model="openai/gpt-5.4-mini",
                usage_event_key=uuid.uuid4().hex,
                price_snapshot=captured_chat_price_snapshot(),
                charge_plan=_local_charge_plan("openai/gpt-5.4-mini"),
                context=LLMUsageContext(budget_context=context),
            )
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 0


async def test_concurrent_pooled_chats_share_one_cap_without_blocking_independent_account(monkeypatch):
    from framework.budget import funder_runtime
    from framework.budget.funder_enrollment import enroll_funder
    from framework.budget.identity import canonical_budget_subject_key
    from framework.plugins.budget_context import BudgetSubject

    async with recovery_stack(monkeypatch) as (sessions, _, independent, independent_fence, authority):
        monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
        hq = BudgetSubject(provider="fabrikam", subjectType="hq_pool", subjectId=uuid.uuid4().hex)
        from framework.budget.policy import BudgetPolicyDocument
        from framework.budget.policy_store import ensure_budget_policy_in_session

        async with sessions() as session:
            policy = await ensure_budget_policy_in_session(
                session,
                policy_id="pooled-qa",
                default_document=BudgetPolicyDocument(monthly_cap_usd=Decimal("0.50050")),
            )
            await session.commit()
        pooled = [
            independent.model_copy(
                update={
                    "funder_subject": hq,
                    "policy_template_id": "pooled-qa",
                    "attribution_subject": BudgetSubject(
                        provider="fabrikam", subjectType="account", subjectId=uuid.uuid4().hex
                    ),
                }
            )
            for _ in range(8)
        ]
        pool_fence = replace(
            independent_fence,
            subject_key=canonical_budget_subject_key(pooled[0]),
            generation=uuid.uuid4(),
            policy_digest=policy.digest,
            cap_usd=policy.document.monthly_cap_usd,
        )
        pool_fence = await enroll_funder(
            sessions, authority, pool_fence, context=pooled[0], actor="qa", reason="two-request shared pool"
        )
        try:
            monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
            monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)

            async def dispatch(context):
                try:
                    attempt = await dispatch_admission.arm_provider_dispatch_accounting(
                        tenant_id="budget-disposable",
                        model="openai/gpt-5.4-mini",
                        usage_event_key=uuid.uuid4().hex,
                        price_snapshot=captured_chat_price_snapshot(),
                        charge_plan=_local_charge_plan("openai/gpt-5.4-mini"),
                        request_params={"messages": [{"role": "user", "content": "hello"}], "max_tokens": 125000},
                        context=LLMUsageContext(budget_context=context),
                    )
                    assert attempt is not None
                    return "allowed"
                except BudgetLimitReached:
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
