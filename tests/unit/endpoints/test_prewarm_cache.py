"""Tests for the chat prompt-cache pre-warm endpoint (``POST /agent/{id}/prewarm``).

The pre-warm fires a near-empty completion that writes the *same* cacheable
prefix (agent-static system message + tool definitions) a real chat turn
produces, so the user's first real message reads a warm provider cache. The
load-bearing guarantee is byte-identity of that prefix; if it drifts by one
byte the provider sees a different prefix and the warm is wasted.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from app.endpoints import execution
from app.endpoints.execution import prewarm_agent_cache
from framework.agents._prompt_mixin import PromptMixin
from framework.budget.providers import tenant_budget_context
from framework.context.tool_context import set_tenant_context
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.llm._prompt_cache import _openai_prompt_cache_key
from framework.llm.model_registry import _REASONING_EFFORT_RANK, ReasoningConfig, get_model_spec, resolve_reasoning
from framework.models.enums import ExecutionType
from tests.fixtures.settings import user_settings_fixture

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _PrefixHost(PromptMixin):
    """Real ``PromptMixin`` host exercising the system-message assembly."""

    def __init__(self) -> None:
        self._include_datetime: bool | None = False
        self.name = "PrewarmAgent"
        self.role = ExecutionType.AGENT
        self._db_agent_id = "agent-db-id"
        self.config = SimpleNamespace(
            voice="default",
            style="default",
            verbosity="medium",
            model_fields_set=set(),
        )

    def list_sub_agents(self) -> list[str]:
        return []


def test_warm_prefix_is_byte_prefix_of_real_system_message() -> None:
    """The warm system message equals the agent-static prefix of a real turn's.

    The warm request context carries no per-user session context, so
    ``_build_system_messages`` returns only layer 1 (the agent-static base
    prompt). A real turn appends layer-2 session context after it, so the real
    system message is byte-identical up to the warm prefix's length.
    """
    host = _PrefixHost()

    warm_context = RuntimeContext(
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        system_prompt_override="<AGENT_STATIC_BASE_PROMPT>",
    )
    real_context = RuntimeContext(
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        system_prompt_override="<AGENT_STATIC_BASE_PROMPT>",
        user_name="Ada Lovelace",
        user_email="ada@example.com",
        runtime_prompt_blocks={
            "crm_context": "<crm>account data</crm>",
            # Per-turn request-scoped block — routed to the user turn, never the system prefix.
            "page": "<page_context>dashboard</page_context>",
        },
    )

    warm_system = host._build_system_messages(request_context=warm_context)[0]["content"]
    real_system = host._build_system_messages(request_context=real_context)[0]["content"]

    assert warm_system.startswith("<AGENT_STATIC_BASE_PROMPT>")
    assert '<agent_invocation mode="direct">' in warm_system
    assert real_system.startswith(warm_system)
    assert len(real_system) > len(warm_system)


def test_warm_prefix_excludes_per_user_and_request_scoped_content() -> None:
    """The warmed region must not carry identity or per-turn request-scoped blocks."""
    host = _PrefixHost()
    warm_system = host._build_system_messages(
        request_context=RuntimeContext(agent_invocation_mode=AgentInvocationMode.DIRECT)
    )[0]["content"]

    assert "Ada" not in warm_system
    assert "crm" not in warm_system
    assert "page_context" not in warm_system

    # And in the real system message, identity/CRM land after the breakpoint
    # while the request-scoped page block is excluded from the system prefix entirely.
    real_context = RuntimeContext(
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        user_name="Ada Lovelace",
        runtime_prompt_blocks={
            "crm_context": "<crm>account data</crm>",
            "page": "<page_context>dashboard</page_context>",
        },
    )
    real_system = host._build_system_messages(request_context=real_context)[0]["content"]
    assert "Ada Lovelace" in real_system
    assert "account data" in real_system
    assert "page_context" not in real_system


class _CaptureLLMService:
    def __init__(self, *, gate: asyncio.Event | None = None) -> None:
        self.chat_kwargs: list[dict] = []
        self.response_kwargs: list[dict] = []
        self.completed = False
        # When set, the captured call blocks until released so a test can prove
        # the endpoint returns without awaiting completion.
        self._gate = gate

    async def create_chat_completion(self, **kwargs):
        self.chat_kwargs.append(kwargs)
        if self._gate is not None:
            await self._gate.wait()
        self.completed = True
        return object()

    async def create_response(self, **kwargs):
        self.response_kwargs.append(kwargs)
        if self._gate is not None:
            await self._gate.wait()
        self.completed = True
        return object()


class _FakeAgent:
    def __init__(
        self,
        model: str,
        *,
        gate: asyncio.Event | None = None,
        role: ExecutionType = ExecutionType.AGENT,
    ) -> None:
        self._db_agent_id = "agent-db-id"
        self.name = "PrewarmAgent"
        self.role = role
        self.config = SimpleNamespace(llm_config={"model": model, "temperature": 0.5})
        self.llm_service = _CaptureLLMService(gate=gate)
        self.last_request_context = None

    def _ensure_initialized(self) -> None:
        return None

    def _build_system_messages(self, *, request_context):
        self.last_request_context = request_context
        return [{"role": "system", "content": "<AGENT_STATIC_BASE_PROMPT>"}]

    def _resolve_selected_tool_definitions(self, selected_tools, *, request_context):
        return [{"type": "function", "function": {"name": "do_thing"}}]


def _patch_prewarm_dependencies(monkeypatch: pytest.MonkeyPatch, agent: _FakeAgent) -> None:
    async def _init(*, current_user, credentials, agent_id):
        return user_settings_fixture(), agent

    async def _load_prompt_configs(_user_id):
        return {}

    async def _load_db_prompt_blocks(*args, **kwargs):
        return []

    async def _resolve(tenant_id, model, *, allow_fallback=True, require_vision=False):
        return SimpleNamespace(model=model)

    monkeypatch.setattr(execution, "_init_authenticated_request", _init)
    monkeypatch.setattr(execution, "_load_prompt_configs", _load_prompt_configs)
    monkeypatch.setattr(execution, "load_db_prompt_blocks", _load_db_prompt_blocks)
    monkeypatch.setattr(execution, "resolve_tenant_model", _resolve)

    def _allow(*args, **kwargs):
        return None

    monkeypatch.setattr(execution, "require_user_or_scoped_machine_principal_any", _allow)


def _fake_user() -> SimpleNamespace:
    # The warm issues a real provider attempt, so the principal must carry the
    # budget context that attempt is admitted against.
    return SimpleNamespace(
        tenant_name="tenant-x",
        user_id="user-1",
        name="Ada",
        email="ada@example.com",
        runtime_budget_context=tenant_budget_context("tenant-x"),
    )


async def _drain_background_warm() -> None:
    """Let the scheduled fire-and-forget warm task run to its first await/return."""
    for _ in range(5):
        await asyncio.sleep(0)


def test_prewarm_route_returns_202_accepted() -> None:
    """The endpoint declares 202 — it acknowledges scheduling, not completion."""
    route = next(r for r in execution.router.routes if getattr(r, "name", None) == "prewarm_agent_cache")
    assert route.status_code == 202


@pytest.mark.asyncio
async def test_prewarm_returns_without_awaiting_the_warm_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request returns immediately while the (gated) warm call is still running.

    Proves the multi-second provider prefill is backgrounded, not awaited inline.
    """
    set_tenant_context("tenant-x")
    gate = asyncio.Event()
    agent = _FakeAgent("anthropic/claude-opus-4-8", gate=gate)
    _patch_prewarm_dependencies(monkeypatch, agent)

    result = await prewarm_agent_cache(id="agent-db-id", current_user=_fake_user(), credentials=None)

    assert result == {"status": "scheduled", "model": "anthropic/claude-opus-4-8"}
    # The warm task is dispatched but blocked on the gate — the endpoint returned
    # without waiting for it to complete.
    await _drain_background_warm()
    assert len(agent.llm_service.chat_kwargs) == 1
    assert agent.llm_service.completed is False

    gate.set()
    await _drain_background_warm()
    assert agent.llm_service.completed is True


def _assert_warm_reasoning_is_the_cheapest_the_model_accepts(model: str, config: ReasoningConfig) -> None:
    """Run the REAL resolver: an intent it rejects kills the warm inside fire_and_forget.

    Asserting the kwarg against a fake service proves nothing — the dispatch
    never happens, so the rejection never surfaces. The resolver is the gate the
    live warm actually passes through.
    """
    spec = get_model_spec(model)
    assert spec is not None and spec.reasoning is not None
    decision = resolve_reasoning(config, spec)
    if spec.reasoning.supports_disabled:
        assert config == ReasoningConfig(mode="disabled")
        assert decision.reason == "disabled"
    else:
        # Cannot stop thinking: the cheapest *supported* intent is its lowest effort.
        assert config.mode == "effort"
        assert config.effort == min(
            spec.reasoning.supported_efforts,
            key=lambda effort: _REASONING_EFFORT_RANK[effort],
        )
        assert decision.reason == "effort"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "anthropic/claude-opus-4-8",  # supports_disabled=True
        "anthropic/claude-opus-5",  # cannot be disabled — rejects mode="disabled"
        "anthropic/claude-sonnet-5",
    ],
)
async def test_anthropic_warm_uses_max_tokens_zero_and_a_reasoning_intent_the_model_accepts(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
) -> None:
    set_tenant_context("tenant-x")
    agent = _FakeAgent(model)
    _patch_prewarm_dependencies(monkeypatch, agent)

    result = await prewarm_agent_cache(id="agent-db-id", current_user=_fake_user(), credentials=None)
    await _drain_background_warm()

    assert result == {"status": "scheduled", "model": model}
    assert agent.llm_service.response_kwargs == []
    assert len(agent.llm_service.chat_kwargs) == 1
    kw = agent.llm_service.chat_kwargs[0]
    assert kw["max_tokens"] == 0
    assert kw["stream"] is False
    # "auto" is not a forced choice; max_tokens=0 forbids forced tool_choice / thinking / streaming.
    assert kw["tool_choice"] == "auto"
    _assert_warm_reasoning_is_the_cheapest_the_model_accepts(model, kw["reasoning"])
    assert "model_" + "use_case" not in kw


@pytest.mark.asyncio
async def test_openai_warm_uses_minimal_budget_and_matching_prompt_cache_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_tenant_context("tenant-x")
    agent = _FakeAgent("openai/gpt-5.4")
    _patch_prewarm_dependencies(monkeypatch, agent)

    result = await prewarm_agent_cache(id="agent-db-id", current_user=_fake_user(), credentials=None)
    await _drain_background_warm()

    assert result == {"status": "scheduled", "model": "openai/gpt-5.4"}
    assert agent.llm_service.chat_kwargs == []
    assert len(agent.llm_service.response_kwargs) == 1
    kw = agent.llm_service.response_kwargs[0]
    assert kw["max_tokens"] == execution._OPENAI_PREWARM_MAX_OUTPUT_TOKENS
    assert kw["stream"] is False
    assert kw["tool_choice"] == "auto"
    assert "model_" + "use_case" not in kw
    warm_key = _openai_prompt_cache_key(model=kw["model"], tenant_id=kw["tenant_id"], agent_name=agent.name)
    real_chat_key = _openai_prompt_cache_key(model="openai/gpt-5.4", tenant_id="tenant-x", agent_name=agent.name)
    assert warm_key is not None
    assert warm_key == real_chat_key


@pytest.mark.asyncio
async def test_prewarm_uses_prompt_overrides_owned_by_the_target_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_tenant_context("tenant-x")
    agent = _FakeAgent("openai/gpt-5.4")
    _patch_prewarm_dependencies(monkeypatch, agent)

    async def _load_db_prompt_blocks(agent_name, **kwargs):
        assert agent_name == agent.name
        assert kwargs == {
            "owner_agent_id": agent._db_agent_id,
            "include_disabled": True,
            "include_all_dynamic_overrides": False,
        }
        return [
            {
                "name": "communication",
                "type": "static",
                "body": "Target agent rules.",
                "owner_agent_id": agent._db_agent_id,
            },
        ]

    monkeypatch.setattr(execution, "load_db_prompt_blocks", _load_db_prompt_blocks)

    result = await prewarm_agent_cache(id="agent-db-id", current_user=_fake_user(), credentials=None)
    await _drain_background_warm()

    assert result == {"status": "scheduled", "model": "openai/gpt-5.4"}
    assert agent.last_request_context.prompt_block_overrides["communication"]["content"] == "Target agent rules."


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["anthropic/claude-opus-4-8", "anthropic/claude-opus-5"])
async def test_sub_agent_anthropic_warm_uses_the_cheapest_supported_reasoning(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
) -> None:
    set_tenant_context("tenant-x")
    agent = _FakeAgent(model, role=ExecutionType.SUB_AGENT)
    _patch_prewarm_dependencies(monkeypatch, agent)

    await prewarm_agent_cache(id="agent-db-id", current_user=_fake_user(), credentials=None)
    await _drain_background_warm()

    assert len(agent.llm_service.chat_kwargs) == 1
    _assert_warm_reasoning_is_the_cheapest_the_model_accepts(model, agent.llm_service.chat_kwargs[0]["reasoning"])
    assert "model_" + "use_case" not in agent.llm_service.chat_kwargs[0]


@pytest.mark.asyncio
async def test_sub_agent_openai_warm_matches_real_sub_agent_cache_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_tenant_context("tenant-x")
    agent = _FakeAgent("openai/gpt-5.4", role=ExecutionType.SUB_AGENT)
    _patch_prewarm_dependencies(monkeypatch, agent)

    await prewarm_agent_cache(id="agent-db-id", current_user=_fake_user(), credentials=None)
    await _drain_background_warm()

    assert len(agent.llm_service.response_kwargs) == 1
    kw = agent.llm_service.response_kwargs[0]
    assert "model_" + "use_case" not in kw
    warm_key = _openai_prompt_cache_key(model=kw["model"], tenant_id=kw["tenant_id"], agent_name=agent.name)
    real_sub_agent_key = _openai_prompt_cache_key(model="openai/gpt-5.4", tenant_id="tenant-x", agent_name=agent.name)
    assert warm_key is not None
    assert warm_key == real_sub_agent_key


@pytest.mark.asyncio
async def test_unsupported_provider_fails_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    set_tenant_context("tenant-x")
    agent = _FakeAgent("gemini/gemini-2.5-pro")
    _patch_prewarm_dependencies(monkeypatch, agent)

    with pytest.raises(HTTPException) as exc_info:
        await prewarm_agent_cache(id="agent-db-id", current_user=_fake_user(), credentials=None)

    # Unsupported providers fail loud synchronously — before any warm is scheduled.
    await _drain_background_warm()
    assert exc_info.value.status_code == 400
    assert agent.llm_service.chat_kwargs == []
    assert agent.llm_service.response_kwargs == []
