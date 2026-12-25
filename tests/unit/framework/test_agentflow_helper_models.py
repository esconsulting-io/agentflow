from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.agents.conversation_title_service import ConversationTitleService
import agentflow_core.app.endpoints.llm as llm_endpoint
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.llm.helper_models import AgentFlowLLMHelper
from agentflow_core.llm.model_registry import (
    ModelSpec,
    ReasoningCapabilities,
)
from agentflow_core.llm.reasoning import (
    ReasoningConfig,
    ReasoningNotSupportedError,
    resolve_reasoning,
)
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
from agentflow_core.tenant_models.model_settings import SUPPORTED_PROVIDER_IDS
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import helper_assignments


def _policy(*models: str) -> TenantModelPolicy:
    return TenantModelPolicy(
        mode="platform",
        configured_providers=SUPPORTED_PROVIDER_IDS,
        allowed_models=frozenset(),
        enabled_models=frozenset(models),
    )


def _client(principal=None) -> AsyncClient:
    app = FastAPI()
    app.include_router(llm_endpoint.router)
    principal = principal or authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|helper-models"), email="helper-models@example.com", tenant_name="tenant-a"
    )
    app.dependency_overrides[get_current_user] = lambda: principal
    app.dependency_overrides[get_current_principal] = lambda: principal
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def test_helper_assignments_name_only_known_helpers() -> None:
    assert TenantLLMService._validate_helper_models({"autocomplete": "openai/gpt-5.4-mini"}) == {
        "autocomplete": "openai/gpt-5.4-mini"
    }
    with pytest.raises(ValueError, match="Unknown helpers in helper_models: 'summaries'"):
        TenantLLMService._validate_helper_models({"autocomplete": None, "summaries": "openai/gpt-5.4-mini"})


def test_unassigned_helper_runs_on_the_default_model_then_the_cheapest_capable_model() -> None:
    assignments = {"autocomplete": None}
    policy = _policy("openai/gpt-5.4", "openai/gpt-5.4-mini")

    cheapest = TenantLLMService.helper_model_for_policy(policy, assignments, AgentFlowLLMHelper.CONVERSATION_TITLE)
    with_default = TenantLLMService.helper_model_for_policy(
        replace(policy, default_model="openai/gpt-5.4"), assignments, AgentFlowLLMHelper.CONVERSATION_TITLE
    )
    off = TenantLLMService.helper_model_for_policy(policy, assignments, AgentFlowLLMHelper.AUTOCOMPLETE)

    assert cheapest is not None and cheapest.model == "openai/gpt-5.4-mini"
    assert with_default is not None and with_default.model == "openai/gpt-5.4"
    assert off is None


async def test_helper_uses_its_exact_admin_assignment() -> None:
    service = TenantLLMService()
    service.get_model_policy_with_helpers = AsyncMock(
        return_value=(
            _policy(
                "openai/gpt-5.4-mini",
                "anthropic/claude-haiku-4-5-20251001",
            ),
            {
                "autocomplete": "anthropic/claude-haiku-4-5-20251001",
                "conversation_title": "openai/gpt-5.4-mini",
                "follow_up_suggestions": None,
                "welcome_intro": "anthropic/claude-haiku-4-5-20251001",
            },
        )
    )

    resolved = await service.resolve_helper_model("tenant-a", AgentFlowLLMHelper.WELCOME_INTRO)

    assert resolved is not None
    assert resolved.model == "anthropic/claude-haiku-4-5-20251001"


def test_unavailable_helper_assignment_continues_down_the_model_waterfall() -> None:
    helper_models = {
        "autocomplete": "openai/gpt-5.4-mini",
        "conversation_title": "openai/gpt-5.4-mini",
        "follow_up_suggestions": None,
        "welcome_intro": "anthropic/claude-haiku-4-5-20251001",
    }

    resolved = TenantLLMService.helper_model_for_policy(
        _policy("openai/gpt-5.4-mini"),
        helper_models,
        AgentFlowLLMHelper.WELCOME_INTRO,
    )

    assert resolved is not None
    assert resolved.model == "openai/gpt-5.4-mini"


def test_null_helper_assignment_turns_the_helper_off() -> None:
    helper_models = {
        "autocomplete": "openai/gpt-5.4-mini",
        "conversation_title": "openai/gpt-5.4-mini",
        "follow_up_suggestions": None,
        "welcome_intro": None,
    }

    resolved = TenantLLMService.helper_model_for_policy(
        _policy("openai/gpt-5.4-mini"),
        helper_models,
        AgentFlowLLMHelper.WELCOME_INTRO,
    )

    assert resolved is None


async def test_persisted_helper_assignment_survives_catalog_availability_drift() -> None:
    """A stored assignment whose model left the live catalog must not fail the
    tenant policy read.

    Availability drift moves that helper down the model waterfall at resolution (the tests above);
    it must never take the tenant down. Re-validating persisted rows against
    the moving catalog is exactly what failed every tenant bootstrap when the
    dev OpenAI inventory stopped listing the stored autocomplete model.
    """
    from contextlib import asynccontextmanager

    drifted = {
        "autocomplete": "openai/model-retired-upstream",
        "conversation_title": None,
        "follow_up_suggestions": None,
        "welcome_intro": None,
        "conversation_topics": None,
    }
    row = ("platform", [], [], [], ["bedrock/amazon.titan-embed-text-v2:0"], drifted, None, None, [], None, None)
    session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [row])))

    @asynccontextmanager
    async def session_factory():
        yield session

    @asynccontextmanager
    async def database_for_tenant(_tenant_id):
        yield SimpleNamespace(async_session_factory=session_factory)

    service = TenantLLMService()
    service._database_for_tenant = database_for_tenant

    _, _, helper_models, _, _, _, _ = await service._load_model_policy_inputs("tenant-a")

    assert helper_models["autocomplete"] == "openai/model-retired-upstream"
    # The write boundary keeps rejecting what the catalog does not carry.
    with pytest.raises(ValueError, match="Unsupported AgentFlow chat model for 'autocomplete'"):
        TenantLLMService._validate_helper_models(drifted)


@pytest.mark.parametrize(
    ("helper", "model", "available"),
    [
        (AgentFlowLLMHelper.FOLLOW_UP_SUGGESTIONS, "openai/gpt-5.4-mini", True),
        (AgentFlowLLMHelper.FOLLOW_UP_SUGGESTIONS, "anthropic/claude-haiku-4-5-20251001", False),
        (AgentFlowLLMHelper.FOLLOW_UP_SUGGESTIONS, "openrouter/poolside/laguna-s-2.1", False),
        (AgentFlowLLMHelper.CONVERSATION_TOPICS, "anthropic/claude-haiku-4-5-20251001", True),
        (AgentFlowLLMHelper.CONVERSATION_TOPICS, "openrouter/poolside/laguna-s-2.1", False),
    ],
)
def test_helper_assignment_requires_the_format_its_provider_request_uses(
    helper: AgentFlowLLMHelper, model: str, available: bool
) -> None:
    helper_models = helper_assignments("openai/gpt-5.4-mini")
    helper_models[helper] = model

    resolved = TenantLLMService.helper_model_for_policy(
        _policy(model),
        helper_models,
        helper,
    )

    if available:
        assert resolved is not None
        assert resolved.model == model
    else:
        assert resolved is None


@pytest.mark.parametrize(
    ("path", "payload", "helper", "expected"),
    [
        (
            "/llm/chat",
            {
                "messages": [{"role": "user", "content": "Write a greeting."}],
                "helper": "welcome_intro",
                "stream": False,
            },
            AgentFlowLLMHelper.WELCOME_INTRO,
            {"content": None, "model": None, "usage": None},
        ),
        (
            "/llm/autocomplete",
            {"partial_prompt": "Draft a follow-up"},
            AgentFlowLLMHelper.AUTOCOMPLETE,
            {"completion": "", "model": None},
        ),
    ],
)
async def test_disabled_helper_skips_the_provider(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    payload: dict[str, object],
    helper: AgentFlowLLMHelper,
    expected: dict[str, object],
) -> None:
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|helper-models"),
        email="helper-models@example.com",
        tenant_name="tenant-a",
    )
    tenant_service = SimpleNamespace(resolve_helper_model=AsyncMock(return_value=None))
    monkeypatch.setattr(llm_endpoint, "get_tenant_llm_service", lambda: tenant_service)
    service_lookup = AsyncMock(side_effect=AssertionError("LLM service must not be used"))
    monkeypatch.setattr(llm_endpoint.ServiceRegistry, "get", service_lookup)

    async with _client(principal) as client:
        response = await client.post(path, json=payload)

    assert response.status_code == 200
    assert response.json() == expected
    service_lookup.assert_not_called()
    tenant_service.resolve_helper_model.assert_awaited_once_with("tenant-a", helper, principal=principal)


async def test_welcome_intro_uses_the_admin_assigned_model(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = _policy("anthropic/claude-haiku-4-5-20251001")
    tenant_service = SimpleNamespace(
        resolve_helper_model=AsyncMock(
            return_value=ResolvedTenantModel(
                model="anthropic/claude-haiku-4-5-20251001",
                policy=policy,
            )
        )
    )
    llm_service = SimpleNamespace(
        create_chat_completion=AsyncMock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Welcome back."))],
                usage=None,
            )
        )
    )
    monkeypatch.setattr(llm_endpoint, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(llm_endpoint.ServiceRegistry, "get", lambda _name: llm_service)

    async with _client() as client:
        response = await client.post(
            "/llm/chat",
            json={
                "messages": [{"role": "user", "content": "Write a greeting."}],
                "helper": "welcome_intro",
                "stream": False,
            },
        )

    assert response.status_code == 200
    assert response.json()["model"] == "anthropic/claude-haiku-4-5-20251001"
    assert llm_service.create_chat_completion.await_args.kwargs["model"] == ("anthropic/claude-haiku-4-5-20251001")


# Shaped like the Bedrock inference-profile specs a platform model policy (for
# example Fabrikam's) registers: no ``reasoning=``, so no reasoning controls.
_BEDROCK_HAIKU = "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"
_BEDROCK_HAIKU_SPEC = ModelSpec(
    "Bedrock Claude Haiku 4.5",
    200_000,
    "bedrock",
    "Haiku via a Bedrock inference profile",
    released_at="2025-10-15",
)


async def _generate_title_with_helper(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    content: str = "Spring yoga promotion ideas",
) -> tuple[str | None, ReasoningConfig]:
    from tests.fixtures.principals import authenticated_principal_fixture

    principal = authenticated_principal_fixture(user_id="title-owner", tenant_name="tenant-a")
    tenant_service = SimpleNamespace(resolve_helper_model=AsyncMock(return_value=SimpleNamespace(model=model)))
    monkeypatch.setattr(
        "agentflow_core.agents.conversation_title_service.get_tenant_llm_service",
        lambda: tenant_service,
    )
    completion = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
    llm_service = SimpleNamespace(create_chat_completion=AsyncMock(return_value=completion))
    service = ConversationTitleService(llm_service=llm_service)
    monkeypatch.setattr(service, "_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(service, "get_title", AsyncMock(return_value=None))
    monkeypatch.setattr("agentflow_core.agents.conversation_title_service.get_auth_principal", lambda: principal)
    monkeypatch.setattr(
        "agentflow_core.database.conversation_title_store.write_generated_title", AsyncMock(return_value=True)
    )

    title = await service.generate_title(
        "Can you help me put together three ideas for a spring membership promotion at our downtown yoga studio?",
        "conv-1",
    )
    tenant_service.resolve_helper_model.assert_awaited_once_with(
        "tenant-a", AgentFlowLLMHelper.CONVERSATION_TITLE, principal=principal
    )
    return title, llm_service.create_chat_completion.await_args.kwargs["reasoning"]


async def test_title_sends_no_reasoning_control_to_a_helper_without_reasoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agentflow_core.llm.model_registry.get_model_spec",
        lambda model: _BEDROCK_HAIKU_SPEC if model == _BEDROCK_HAIKU else None,
    )
    monkeypatch.setattr(
        "agentflow_core.llm.reasoning.get_model_spec",
        lambda model: _BEDROCK_HAIKU_SPEC if model == _BEDROCK_HAIKU else None,
    )

    title, reasoning = await _generate_title_with_helper(monkeypatch, _BEDROCK_HAIKU)

    assert title == "Spring yoga promotion ideas"
    assert reasoning.mode == "omitted"
    # The dispatch boundary accepts this intent, where a bare low-effort pin is
    # rejected before any provider request is made.
    resolve_reasoning(reasoning, _BEDROCK_HAIKU_SPEC)
    with pytest.raises(ReasoningNotSupportedError):
        resolve_reasoning(ReasoningConfig(mode="effort", effort="low"), _BEDROCK_HAIKU_SPEC)


# The same profile once its policy declares extended thinking: effort buckets
# map to a thinking budget that has to fit under the title's max_tokens.
_BEDROCK_HAIKU_BUDGET_THINKING_SPEC = ModelSpec(
    "Bedrock Claude Haiku 4.5",
    200_000,
    "bedrock",
    "Haiku via a Bedrock inference profile",
    reasoning=ReasoningCapabilities(
        state="supported",
        effort_support="allowlist",
        supported_efforts=("none", "low", "medium", "high"),
        default_effort="low",
        supports_enabled=True,
        supports_disabled=True,
        supports_max_tokens=True,
    ),
    thinking_mechanism="budget",
    released_at="2025-10-15",
)


async def test_title_turns_thinking_off_for_a_budget_thinking_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agentflow_core.llm.model_registry.get_model_spec",
        lambda model: _BEDROCK_HAIKU_BUDGET_THINKING_SPEC if model == _BEDROCK_HAIKU else None,
    )
    monkeypatch.setattr(
        "agentflow_core.llm.reasoning.get_model_spec",
        lambda model: _BEDROCK_HAIKU_BUDGET_THINKING_SPEC if model == _BEDROCK_HAIKU else None,
    )

    title, reasoning = await _generate_title_with_helper(monkeypatch, _BEDROCK_HAIKU)

    assert title == "Spring yoga promotion ideas"
    # "low" is a 1024-token thinking budget; the title's max_tokens is 100, so
    # dispatch rejects a low-effort pin before any provider request is made.
    assert reasoning.mode == "disabled"
    assert resolve_reasoning(reasoning, _BEDROCK_HAIKU_BUDGET_THINKING_SPEC).effective_effort is None


async def test_title_keeps_low_reasoning_for_a_reasoning_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    title, reasoning = await _generate_title_with_helper(monkeypatch, "openai/gpt-5.4-mini")

    assert title == "Spring yoga promotion ideas"
    assert (reasoning.mode, reasoning.effort) == ("effort", "low")
