"""Opt-in native OpenRouter qualification against a disposable, funded tenant."""

from decimal import Decimal
import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from agentflow_core.context.tool_context import current_auth_principal
from agentflow_core.decisions import jobs, service
from agentflow_core.decisions.models import DecisionSubmission
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.real_api]


@pytest.mark.parametrize("model", ["openrouter/typesafe/jev-1.14", "openrouter/perplexity/pplx-decider-v1.2"])
async def test_native_provider_accepts_questions_and_returns_accountable_predictions(
    processing_tenant, funded_processing_tenant, monkeypatch, model
):
    # Qualification is explicitly opt-in and does not read a developer's .env in CI.
    key = os.environ["DECISION_QUALIFICATION_OPENROUTER_KEY"]
    budget, fence, authority = funded_processing_tenant
    principal = authenticated_principal_fixture(
        user_id="decision-live-qualification", tenant_name=processing_tenant, runtime_budget_context=budget
    )
    llm = service.get_tenant_llm_service()
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset({"openrouter"}),
        allowed_models=frozenset(),
        enabled_models=frozenset({model}),
        default_decision_model=model,
    )
    monkeypatch.setattr(llm, "get_model_configuration_snapshot", AsyncMock(return_value=([], policy, {})))
    monkeypatch.setattr(
        llm,
        "resolve_litellm_credentials",
        AsyncMock(
            return_value=ResolvedLiteLLMCredentials(
                params={"api_key": key}, billing_scope_id="local-development", credential_version_id="local-development"
            )
        ),
    )
    token = current_auth_principal.set(principal)
    try:
        response = await jobs.submit_decisions(
            DecisionSubmission(
                request_id=str(uuid4()),
                model=model,
                blocking=True,
                items=[{"id": "synthetic", "state": "Calculate two plus two using arithmetic."}],
                questions={
                    "research": {"type": "noul", "instructions": "Does this request require external research?"},
                    "team": {
                        "type": "choice",
                        "instructions": "Choose the request category",
                        "criteria": {"math": "Arithmetic", "news": "Current news"},
                    },
                    "complexity": {
                        "type": "score",
                        "instructions": "Rate the complexity",
                        "criteria": ["Simple arithmetic", "Advanced mathematics"],
                    },
                },
            ),
            principal,
        )
        assert response.status == "completed"
        (result,) = response.results
        assert result.status == "succeeded", str(result.model_dump(exclude={"answers"}))
        assert set(result.answers) == {"research", "team", "complexity"}
        assert result.provider_request_id is not None
        assert result.cost_usd is not None
        cost = Decimal(result.cost_usd)
        assert Decimal(0) <= cost < Decimal("0.10")
        assert (await authority.read(fence)).settled_usd == cost.quantize(Decimal("0.00000001"))
        print(f"Qualified {model}: served={result.model} exact_cost_usd={result.cost_usd}")
    finally:
        current_auth_principal.reset(token)
