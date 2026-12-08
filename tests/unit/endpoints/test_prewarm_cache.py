"""Tests for the chat prompt-cache pre-warm endpoint (``POST /agents/{id}/prewarm``).

The pre-warm fires a near-empty completion that writes the *same* cacheable
prefix (agent-static system message + tool definitions) a real chat turn
produces, so the user's first real message reads a warm provider cache. The
load-bearing guarantee is byte-identity of that prefix; if it drifts by one
byte the provider sees a different prefix and the warm is wasted.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app import agent_start_service as execution
from app.agent_start_service import prewarm_agent_cache
from framework.agents._prompt_mixin import PromptMixin
from framework.agents.agent import Agent
from framework.budget.providers import tenant_budget_context
from framework.context.tool_context import set_tenant_context
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.llm.model_registry import get_model_spec
from framework.llm.reasoning import (
    ReasoningConfig,
    resolve_reasoning,
)
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from tests.fixtures.prompt_blocks import prompt_block_row
from tests.fixtures.settings import user_settings_fixture


class _PrefixHost(PromptMixin):
    """Real ``PromptMixin`` host exercising the system-message assembly."""

    def __init__(self) -> None:
        self._include_datetime: bool | None = False
        self.name = "PrewarmAgent"
        self.role = ExecutionType.AGENT
        self._db_agent_id = "agent-db-id"
        self.config = AgentConfig(name=self.name, description="Prewarm system-message fixture")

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
        memory_enabled=True,
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        system_prompt_override="<AGENT_STATIC_BASE_PROMPT>",
    )
    real_context = RuntimeContext(
        memory_enabled=True,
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


@pytest.mark.asyncio
async def test_prewarm_prefix_uses_only_the_selected_agents_owned_prompt(monkeypatch) -> None:
    from framework.prompts.block_registry import prompt_block_registry, static_block
    from framework.prompts.db_blocks import filter_db_prompt_blocks_for_agent

    host = _PrefixHost()
    owned = prompt_block_row("role", owner_agent_id=host._db_agent_id, body="Selected agent role.")
    rows = [
        owned,
        owned.model_copy(update={"owner_agent_id": "sibling-id", "body": "Sibling role."}),
        owned.model_copy(update={"owner_agent_id": None, "body": "Shared role."}),
    ]

    async def load_rows(agent_name, **kwargs):
        return filter_db_prompt_blocks_for_agent(rows, agent_name, **kwargs)

    async def load_configs(_user_id):
        return {host._db_agent_id: {"block_ids": ["role"]}}

    monkeypatch.setattr(execution, "load_db_prompt_blocks", load_rows)
    monkeypatch.setattr(execution, "_load_prompt_configs", load_configs)
    monkeypatch.setattr(prompt_block_registry, "_blocks", {})
    static_block("role", "Framework role.", agents=[host.name])
    context = await execution._build_prewarm_request_context(
        user_id="user-1",
        agent_name=host.name,
        owner_agent_id=host._db_agent_id,
        budget_context=tenant_budget_context("tenant-x"),
        memory_enabled=True,
    )
    prompt = host._build_system_messages(request_context=context)[0]["content"]
    assert "Selected agent role." in prompt
    assert "Sibling role." not in prompt
    assert "Shared role." not in prompt
    assert "Framework role." not in prompt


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
    def __init__(self, model: str, *, gate: asyncio.Event | None = None) -> None:
        self._db_agent_id = "agent-db-id"
        self.name = "PrewarmAgent"
        self.config = SimpleNamespace(available=True, llm_config={"model": model, "temperature": 0.5})
        self.llm_service = _CaptureLLMService(gate=gate)
        self.last_request_context = None

    def _ensure_initialized(self) -> None:
        return None

    async def bind_runtime_artifact_types(self, request_context) -> frozenset[str]:
        return frozenset()

    def _build_system_messages(self, *, request_context):
        self.last_request_context = request_context
        return [{"role": "system", "content": "<AGENT_STATIC_BASE_PROMPT>"}]

    def _resolve_selected_tool_definitions(self, selected_tools, *, request_context):
        return [{"type": "function", "function": {"name": "do_thing"}}]


def _patch_prewarm_dependencies(monkeypatch: pytest.MonkeyPatch, agent: _FakeAgent) -> list[object]:
    async def _init(current_user, agent_id, timings_ms=None):
        return agent, False

    async def _load_prompt_configs(_user_id):
        return {}

    async def _load_db_prompt_blocks(*args, **kwargs):
        return []

    resolved_principals: list[object] = []

    async def _resolve(tenant_id, model, *, task, principal=None, allow_fallback=True, require_vision=False):
        resolved_principals.append(principal)
        return SimpleNamespace(model=model or "openai/gpt-5.4", policy=SimpleNamespace(mode="platform"))

    monkeypatch.setattr(execution, "_load_authenticated_agent", _init)
    monkeypatch.setattr(execution, "_bind_authenticated_request_context", lambda *_: None)
    monkeypatch.setattr(execution, "_load_prompt_configs", _load_prompt_configs)
    monkeypatch.setattr(execution, "load_db_prompt_blocks", _load_db_prompt_blocks)
    monkeypatch.setattr(execution, "resolve_tenant_model", _resolve)
    monkeypatch.setattr(
        "framework.execution.request_preparation._load_user_settings",
        AsyncMock(return_value=user_settings_fixture()),
    )

    def _allow(*args, **kwargs):
        return None

    monkeypatch.setattr(execution, "require_user_or_scoped_machine_principal_any", _allow)
    return resolved_principals


def _fake_user() -> SimpleNamespace:
    # The warm issues a real provider attempt, so the principal must carry the
    # budget context that attempt is admitted against.
    return SimpleNamespace(
        tenant_name="tenant-x",
        user_id="user-1",
        name="Ada",
        email="ada@example.com",
        runtime_budget_context=tenant_budget_context("tenant-x"),
        runtime_provider=None,
        runtime_context={},
        runtime_scope_path=(),
    )


async def _drain_background_warm() -> None:
    """Let the scheduled fire-and-forget warm task run to its first await/return."""
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_prewarm_bounds_backend_preparation_and_returns_capacity_on_cancel(monkeypatch):
    agent = _FakeAgent("anthropic/claude-sonnet-4-5")
    _patch_prewarm_dependencies(monkeypatch, agent)
    first_wave, replacement, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    started, active, peak = [], 0, 0

    async def blocked_init(current_user, agent_id, timings_ms=None):
        nonlocal active, peak
        started.append(agent_id)
        active += 1
        peak = max(peak, active)
        if len(started) == 2:
            first_wave.set()
        if len(started) == 3:
            replacement.set()
        try:
            await release.wait()
            raise HTTPException(status_code=400, detail="Invalid fixture configuration")
        finally:
            active -= 1

    monkeypatch.setattr(execution, "_load_authenticated_agent", blocked_init)
    monkeypatch.setattr(execution, "_bind_authenticated_request_context", lambda *_: None)
    tasks = [
        asyncio.create_task(prewarm_agent_cache(id=str(index), current_user=_fake_user(), credentials=None))
        for index in range(5)
    ]
    try:
        await asyncio.wait_for(first_wave.wait(), timeout=2)
        assert len(started) == 2
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        await asyncio.wait_for(replacement.wait(), timeout=2)
        release.set()
        errors = await asyncio.gather(*tasks[1:], return_exceptions=True)
        assert peak == 2 and active == 0
        assert all(isinstance(error, HTTPException) and error.status_code == 400 for error in errors)
        assert all(error.detail == "Invalid fixture configuration" for error in errors)
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("memory_enabled", [True, False])
async def test_prewarm_returns_without_awaiting_the_warm_completion(
    monkeypatch: pytest.MonkeyPatch,
    memory_enabled: bool,
) -> None:
    """The request returns immediately while the (gated) warm call is still running.

    Proves the multi-second provider prefill is backgrounded, not awaited inline.
    """
    set_tenant_context("tenant-x")
    gate = asyncio.Event()
    agent = _FakeAgent("anthropic/claude-opus-4-8", gate=gate)
    _patch_prewarm_dependencies(monkeypatch, agent)
    monkeypatch.setattr(
        "framework.execution.request_preparation._load_user_settings",
        AsyncMock(return_value=user_settings_fixture({"capabilities": {"memoryEnabled": memory_enabled}})),
    )
    filter_host = Agent(name=agent.name, llm_service=agent.llm_service)
    definitions = [{"type": "function", "function": {"name": name}} for name in ("do_thing", "save_memory")]
    monkeypatch.setattr(
        agent,
        "_resolve_selected_tool_definitions",
        lambda _selected, *, request_context: filter_host._filter_tool_definitions_for_runtime(
            definitions, request_context=request_context
        ),
    )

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
    assert [tool["function"]["name"] for tool in agent.llm_service.chat_kwargs[0]["tools"]] == (
        ["do_thing", "save_memory"] if memory_enabled else ["do_thing"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "configured", "expected"),
    [
        # Unconfigured: the model's catalog default, as the turn sends it.
        ("anthropic/claude-opus-4-8", {}, ReasoningConfig(mode="enabled")),
        ("anthropic/claude-sonnet-5", {}, ReasoningConfig(mode="enabled")),
        (
            "anthropic/claude-opus-4-8",
            {"reasoning": {"mode": "effort", "effort": "high"}},
            ReasoningConfig(mode="effort", effort="high"),
        ),
        (
            "anthropic/claude-opus-5",
            {"reasoning": {"mode": "effort", "effort": "medium"}},
            ReasoningConfig(mode="effort", effort="medium"),
        ),
    ],
)
async def test_adaptive_anthropic_warm_sends_the_reasoning_the_agent_turn_sends(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    configured: dict,
    expected: ReasoningConfig,
) -> None:
    """Adaptive thinking keys the tools+system cache on effort; any other effort warms a cache the turn never reads."""
    set_tenant_context("tenant-x")
    agent = _FakeAgent(model)
    agent.config.llm_config.update(configured)
    _patch_prewarm_dependencies(monkeypatch, agent)

    result = await prewarm_agent_cache(id="agent-db-id", current_user=_fake_user(), credentials=None)
    await _drain_background_warm()

    assert result == {"status": "scheduled", "model": model}
    assert agent.llm_service.response_kwargs == []
    assert len(agent.llm_service.chat_kwargs) == 1
    assert agent.llm_service.chat_kwargs[0]["reasoning"] == expected


@pytest.mark.asyncio
async def test_budget_thinking_anthropic_warm_disables_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    """Budget thinking rejects ``max_tokens=0`` (it must exceed ``budget_tokens``), so the warm never carries it."""
    set_tenant_context("tenant-x")
    model = "anthropic/claude-haiku-4-5-20251001"
    agent = _FakeAgent(model)
    agent.config.llm_config["reasoning"] = {"mode": "effort", "effort": "high"}
    _patch_prewarm_dependencies(monkeypatch, agent)

    await prewarm_agent_cache(id="agent-db-id", current_user=_fake_user(), credentials=None)
    await _drain_background_warm()

    warm_reasoning = agent.llm_service.chat_kwargs[0]["reasoning"]
    assert warm_reasoning == ReasoningConfig(mode="disabled")
    assert resolve_reasoning(warm_reasoning, get_model_spec(model)).reason == "disabled"


@pytest.mark.asyncio
async def test_openai_warm_uses_the_responses_api_the_real_chat_path_uses(monkeypatch: pytest.MonkeyPatch) -> None:
    """A chat-completions warm writes a different prefix than the Responses-API turn would read."""
    set_tenant_context("tenant-x")
    agent = _FakeAgent("openai/gpt-5.4")
    _patch_prewarm_dependencies(monkeypatch, agent)

    result = await prewarm_agent_cache(id="agent-db-id", current_user=_fake_user(), credentials=None)
    await _drain_background_warm()

    assert result == {"status": "scheduled", "model": "openai/gpt-5.4"}
    assert agent.llm_service.chat_kwargs == []
    assert len(agent.llm_service.response_kwargs) == 1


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
            "include_unavailable": True,
            "include_all_dynamic_overrides": False,
        }
        return [prompt_block_row("communication", body="Target agent rules.", owner_agent_id=agent._db_agent_id)]

    monkeypatch.setattr(execution, "load_db_prompt_blocks", _load_db_prompt_blocks)

    result = await prewarm_agent_cache(id="agent-db-id", current_user=_fake_user(), credentials=None)
    await _drain_background_warm()

    assert result == {"status": "scheduled", "model": "openai/gpt-5.4"}
    assert agent.last_request_context.prompt_block_overrides["communication"].body == "Target agent rules."


@pytest.mark.asyncio
async def test_unsupported_provider_fails_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    set_tenant_context("tenant-x")
    agent = _FakeAgent("gemini/gemini-3.1-pro-preview")
    _patch_prewarm_dependencies(monkeypatch, agent)

    with pytest.raises(HTTPException) as exc_info:
        await prewarm_agent_cache(id="agent-db-id", current_user=_fake_user(), credentials=None)

    # Unsupported providers fail loud synchronously — before any warm is scheduled.
    await _drain_background_warm()
    assert exc_info.value.status_code == 400
    assert agent.llm_service.chat_kwargs == []
    assert agent.llm_service.response_kwargs == []


async def test_prewarm_skips_user_settings_but_keeps_authenticated_agent_admission(monkeypatch):
    from unittest.mock import AsyncMock

    from tests.fixtures.principals import authenticated_principal_fixture

    agent = _FakeAgent("openai/gpt-5.4-mini")
    loader = execution._load_authenticated_agent
    binder = execution._bind_authenticated_request_context
    resolved_principals = _patch_prewarm_dependencies(monkeypatch, agent)
    monkeypatch.setattr(execution, "_load_authenticated_agent", loader)
    monkeypatch.setattr(execution, "_bind_authenticated_request_context", binder)
    monkeypatch.setattr(execution, "get_agent_by_id", AsyncMock(return_value=agent))
    admin = AsyncMock(return_value=True)
    monkeypatch.setattr(execution, "_resolve_request_tool_context_admin", admin)
    unused = AsyncMock(side_effect=AssertionError("Prewarm read unused user settings"))
    monkeypatch.setattr(execution, "_load_user_settings", unused)
    principal = authenticated_principal_fixture(user_id="warm-reader", tenant_name="tenant-x")
    set_tenant_context("tenant-x")
    result = await prewarm_agent_cache(id="agent-db-id", current_user=principal, credentials=None)
    assert result["status"] in {"scheduled", "warm"}
    assert resolved_principals == [principal]
    admin.assert_awaited_once_with(principal)
    unused.assert_not_awaited()
    await _drain_background_warm()
