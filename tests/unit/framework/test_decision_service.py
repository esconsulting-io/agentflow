"""Exercise the native decision request and exact settlement at the provider transport boundary."""

from decimal import Decimal
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.decisions import service
from agentflow_core.decisions.models import DecisionItem, DecisionRequest
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials


@pytest.fixture
def native_provider(monkeypatch):
    from agentflow_core.llm.providers import openrouter

    payload = {
        "id": "decision-provider-1",
        "model": "typesafe/jev-1.14-20261014",
        "provider": "TypeSafe",
        "answers": {"research": {"type": "noul", "noul": 0.8, "confidence": 0.8}},
        "usage": {"input_tokens": 20, "output_tokens": 0, "cost": 0.001},
    }
    calls = []

    async def send(request):
        calls.append({"url": str(request.url), "body": json.loads(request.content)})
        # Deliberately finer than binary float: the exact provider charge must survive the real SDK transform.
        content = json.dumps(payload).replace('"cost": 0.001', '"cost": 0.000000123456789012345678901')
        return httpx.Response(200, content=content.encode())

    client = httpx.AsyncClient(transport=httpx.MockTransport(send))
    monkeypatch.setattr(openrouter, "get_shared_http_client", lambda: client)
    monkeypatch.setattr(service, "admit_llm_request", AsyncMock())
    admission = AsyncMock(return_value=None)
    settlement = AsyncMock(return_value=True)
    monkeypatch.setattr(service, "arm_provider_dispatch_accounting", admission)
    monkeypatch.setattr(service, "record_llm_usage_event", settlement)
    return payload, calls, admission, settlement


async def evaluate(questions=None):
    return await service.evaluate_decision_item(
        item=DecisionItem(id="request", state="Find the latest filing"),
        request=DecisionRequest(
            items=[{"id": "request", "state": "Find the latest filing"}],
            questions=questions
            if questions is not None
            else {"research": {"type": "noul", "instructions": "Does it need external research?"}},
        ),
        prepared=service.PreparedDecision(
            "openrouter/typesafe/jev-1.14",
            ResolvedLiteLLMCredentials(
                params={"api_key": "test-only"}, billing_scope_id="test-platform", credential_version_id="test-version"
            ),
        ),
        tenant_id="test-tenant",
        usage_context=LLMUsageContext(agent_name="ExampleAgent"),
        usage_event_key="decision:test-item",
    )


async def test_native_transport_output_and_exact_charge_use_the_same_admitted_operation(native_provider):
    _, calls, admission, settlement = native_provider
    result = await evaluate()
    assert result.status == "succeeded"
    assert result.answers["research"].noul == 0.8
    assert result.model == "typesafe/jev-1.14-20261014"
    assert result.cost_usd == "0.000000123456789012345678901"
    assert len(calls) == 1
    assert calls[0]["url"] == "https://openrouter.ai/api/alpha/decisions"
    assert calls[0]["body"]["model"] == "typesafe/jev-1.14"
    assert calls[0]["body"]["questions"]["research"]["type"] == "noul"
    assert admission.call_args.kwargs["operation"] == "decision"
    charge = settlement.call_args.kwargs
    assert charge["total_cost_usd"] == Decimal(result.cost_usd)
    assert charge["metadata"]["operation"] == "decision"
    assert charge["usage_event_key"] == "decision:test-item"


@pytest.mark.parametrize(
    ("status", "expected"), [(401, "failed"), (503, "submission_unknown"), (200, "submission_unknown")]
)
async def test_only_proven_rejections_release_decision_holds(monkeypatch, native_provider, status, expected):
    from agentflow_core.llm.providers import openrouter

    _, _, admit, settle = native_provider
    attempt = object()
    admit.return_value = attempt
    refused = AsyncMock()
    unknown = AsyncMock()
    monkeypatch.setattr(service, "cancel_provider_dispatch_attempt", refused)
    monkeypatch.setattr(service, "record_provider_dispatch_unknown", unknown)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(status, json={}))) as client:
        monkeypatch.setattr(openrouter, "get_shared_http_client", lambda: client)
        result = await evaluate()
    assert result.status == expected
    if expected == "failed":
        refused.assert_awaited_once_with(attempt, any_phase=True)
        unknown.assert_not_awaited()
    else:
        refused.assert_not_awaited()
        unknown.assert_awaited_once_with(attempt, reason="decision_receipt_missing")
    settle.assert_not_awaited()


async def test_budget_rejection_prevents_provider_traffic(native_provider):
    _, calls, admission, settlement = native_provider
    admission.side_effect = RuntimeError("budget denied")
    with pytest.raises(RuntimeError, match="budget denied"):
        await evaluate()
    assert calls == []
    settlement.assert_not_awaited()


async def test_paid_malformed_answer_is_settled_without_a_routing_value_or_retry(native_provider):
    payload, calls, _, settlement = native_provider
    payload["answers"] = {}
    result = await evaluate()
    assert result.status == "failed"
    assert result.answers == {}
    assert result.retryable is False
    assert len(calls) == 1
    assert settlement.call_args.kwargs["total_cost_usd"] == Decimal("0.000000123456789012345678901")


async def test_refusal_is_a_charged_non_success_outcome(native_provider):
    payload, _, _, settlement = native_provider
    payload["answers"] = {"research": {"type": "refusal"}}
    result = await evaluate()
    assert result.status == "refused"
    assert result.answers["research"].type == "refusal"
    settlement.assert_awaited_once()


async def test_choice_and_score_use_native_criteria_and_preserve_distributions(native_provider):
    payload, calls, _, _ = native_provider
    payload["answers"] = {
        "team": {"type": "choice", "choice": "support", "probabilities": {"sales": 0.1, "support": 0.9}},
        "priority": {
            "type": "score",
            "legend": {"0": "Low", "1": "High"},
            "score": 0.7,
            "probabilities": {"0": 0.3, "1": 0.7},
        },
    }
    result = await evaluate(
        {
            "team": {
                "type": "choice",
                "instructions": "Which team?",
                "criteria": {"sales": "Sales", "support": "Support"},
            },
            "priority": {"type": "score", "instructions": "Urgency?", "criteria": ["Low", "High"]},
        }
    )
    assert result.status == "succeeded"
    assert result.answers["team"].choice == "support"
    assert result.answers["priority"].score == 0.7
    assert calls[0]["body"]["questions"]["team"]["criteria"] == {"sales": "Sales", "support": "Support"}
    assert calls[0]["body"]["questions"]["priority"]["criteria"] == ["Low", "High"]


async def test_invalid_served_model_preserves_the_charge_and_explicit_failure(native_provider):
    payload, calls, _, settlement = native_provider
    payload["model"] = 42
    result = await evaluate()
    assert result.status == "failed"
    assert result.model is None
    assert result.cost_usd == "0.000000123456789012345678901"
    assert result.answers == {}
    assert len(calls) == 1
    assert settlement.call_args.kwargs["success"] is False


async def test_model_policy_requires_an_enabled_native_model_before_credentials_are_read(monkeypatch):
    from dataclasses import replace

    from agentflow_core.context.tool_context import current_auth_principal
    from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
    from tests.fixtures.principals import authenticated_principal_fixture

    principal = authenticated_principal_fixture(user_id="decision-policy", tenant_name="test-tenant")
    token = current_auth_principal.set(principal)
    llm = service.get_tenant_llm_service()
    model = "openrouter/typesafe/jev-1.14"
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset({"openrouter"}),
        allowed_models=frozenset(),
        enabled_models=frozenset(),
    )
    snapshot = AsyncMock(return_value=([], policy, {}))
    credentials = AsyncMock(
        return_value=ResolvedLiteLLMCredentials(
            params={"api_key": "test-only"}, billing_scope_id="test", credential_version_id="test"
        )
    )
    monkeypatch.setattr(llm, "get_model_configuration_snapshot", snapshot)
    monkeypatch.setattr(llm, "resolve_litellm_credentials", credentials)
    request = DecisionRequest(
        items=[{"id": "one", "state": "request"}],
        questions={"research": {"type": "noul", "instructions": "Needs research?"}},
    )
    try:
        with pytest.raises(ValueError, match="Choose a decision model"):
            await service.prepare_decision(request, "test-tenant")
        with pytest.raises(ValueError, match="disabled or not allowed"):
            await service.prepare_decision(request.model_copy(update={"model": model}), "test-tenant")
        credentials.assert_not_awaited()
        snapshot.return_value = (
            [],
            replace(policy, enabled_models=frozenset({model}), default_decision_model=model),
            {},
        )
        assert (await service.prepare_decision(request, "test-tenant")).model == model
        credentials.assert_awaited_once()
    finally:
        current_auth_principal.reset(token)
