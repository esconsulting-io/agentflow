from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

import app.endpoints.llm as llm_endpoint
from app.middleware.auth0_middleware import get_current_principal, get_current_user
from framework.llm.helper_models import AgentFlowLLMHelper, default_agentflow_helper_models
from framework.llm.model_registry import (
    ModelSpec,
    ReasoningCapabilities,
    ReasoningConfig,
    ReasoningNotSupportedError,
    resolve_reasoning,
)
from framework.services.conversation_title_service import ConversationTitleService
from framework.services.tenant_llm_service import ResolvedTenantModel, TenantLLMService, TenantModelPolicy
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


def _policy(*models: str) -> TenantModelPolicy:
    return TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset(),
        allowed_models=frozenset(),
        enabled_models=frozenset(models),
    )


def _client() -> AsyncClient:
    app = FastAPI()
    app.include_router(llm_endpoint.router)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|helper-models"),
        email="helper-models@example.com",
        tenant_name="tenant-a",
    )
    app.dependency_overrides[get_current_user] = lambda: principal
    app.dependency_overrides[get_current_principal] = lambda: principal
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def test_helper_assignments_require_the_complete_contract() -> None:
    with pytest.raises(ValueError, match="must contain exactly"):
        TenantLLMService._validate_helper_models({"autocomplete": "openai/gpt-5.4-mini"})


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


def test_helper_is_off_instead_of_falling_back_when_its_assignment_is_unavailable() -> None:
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

    assert resolved is None


async def test_persisted_helper_assignment_survives_catalog_availability_drift() -> None:
    """A stored assignment whose model left the live catalog must not fail the
    tenant policy read.

    Availability drift turns that helper off at resolution (the tests above);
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
    row = ("platform", [], [], [], ["bedrock/amazon.titan-embed-text-v2:0"], drifted, None, None, None)
    session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [row])))

    @asynccontextmanager
    async def session_factory():
        yield session

    @asynccontextmanager
    async def database_for_tenant(_tenant_id):
        yield SimpleNamespace(async_session_factory=session_factory)

    service = TenantLLMService()
    service._database_for_tenant = database_for_tenant

    _, _, helper_models, _, _ = await service._load_model_policy_inputs("tenant-a")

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
    helper_models = default_agentflow_helper_models()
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
    tenant_service = SimpleNamespace(resolve_helper_model=AsyncMock(return_value=None))
    monkeypatch.setattr(llm_endpoint, "get_tenant_llm_service", lambda: tenant_service)
    service_lookup = AsyncMock(side_effect=AssertionError("LLM service must not be used"))
    monkeypatch.setattr(llm_endpoint.ServiceRegistry, "get", service_lookup)

    async with _client() as client:
        response = await client.post(path, json=payload)

    assert response.status_code == 200
    assert response.json() == expected
    service_lookup.assert_not_called()
    tenant_service.resolve_helper_model.assert_awaited_once_with("tenant-a", helper)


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


async def test_title_uses_deterministic_fallback_when_its_helper_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_service = SimpleNamespace(resolve_helper_model=AsyncMock(return_value=None))
    monkeypatch.setattr(
        "framework.services.tenant_llm_service.get_tenant_llm_service",
        lambda: tenant_service,
    )
    llm_service = SimpleNamespace(create_chat_completion=AsyncMock())
    service = ConversationTitleService(llm_service=llm_service)
    monkeypatch.setattr(service, "_current_cache_tenant", lambda: "tenant-a")
    monkeypatch.setattr(service, "get_title", AsyncMock(return_value=None))
    persist_title = AsyncMock()
    monkeypatch.setattr(service, "_persist_title_to_database", persist_title)

    title = await service.generate_title(
        "Summarize the renewal blockers and next steps",
        "conv-1",
        max_length=24,
    )

    assert title == "Summarize the renewal..."
    llm_service.create_chat_completion.assert_not_awaited()
    persist_title.assert_awaited_once_with("conv-1", title, tenant="tenant-a")


# Shaped like the Bedrock inference-profile specs a platform model policy (for
# example Xplor's) registers: no ``reasoning=``, so no reasoning controls.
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
    tenant_service = SimpleNamespace(resolve_helper_model=AsyncMock(return_value=SimpleNamespace(model=model)))
    monkeypatch.setattr(
        "framework.services.tenant_llm_service.get_tenant_llm_service",
        lambda: tenant_service,
    )
    completion = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
    llm_service = SimpleNamespace(create_chat_completion=AsyncMock(return_value=completion))
    service = ConversationTitleService(llm_service=llm_service)
    monkeypatch.setattr(service, "_current_cache_tenant", lambda: "tenant-a")
    monkeypatch.setattr(service, "get_title", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "_persist_title_to_database", AsyncMock())

    title = await service.generate_title(
        "Can you help me put together three ideas for a spring membership promotion at our downtown yoga studio?",
        "conv-1",
    )
    return title, llm_service.create_chat_completion.await_args.kwargs["reasoning"]


async def test_title_sends_no_reasoning_control_to_a_helper_without_reasoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "framework.llm.model_registry.get_model_spec",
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
        "framework.llm.model_registry.get_model_spec",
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


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('"Spring yoga promotion ideas"', "Spring yoga promotion ideas"),
        ("\u201cSpring yoga promotion ideas\u201d", "Spring yoga promotion ideas"),
        ('Spring "yoga" promotion ideas', 'Spring "yoga" promotion ideas'),
        ('"Spring yoga promotion ideas', '"Spring yoga promotion ideas'),
    ],
)
async def test_title_drops_one_pair_of_wrapping_quotes(
    monkeypatch: pytest.MonkeyPatch, content: str, expected: str
) -> None:
    title, _ = await _generate_title_with_helper(monkeypatch, "openai/gpt-5.4-mini", content=content)

    assert title == expected
