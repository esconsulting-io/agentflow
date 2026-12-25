"""Prewarm through the real principal guard, substituting only the agent and its dependencies."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.app import agent_prewarm, agent_start_service as execution
from agentflow_core.app.endpoints import request_context
from agentflow_core.budget import BudgetContext
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.settings import user_settings_fixture
from tests.utils.principal_fakes import human_principal


def prewarm_principal(tenant: str, budget: BudgetContext, *, subject: str = "user-1") -> AuthenticatedPrincipal:
    return human_principal(subject=subject, tenant_name=tenant, runtime_budget_context=budget)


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


class FakePrewarmAgent:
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


def patch_prewarm_dependencies(monkeypatch: pytest.MonkeyPatch, agent: FakePrewarmAgent) -> list[object]:
    async def _load_prompt_configs(_user_id):
        return {}

    async def _load_db_prompt_blocks(*args, **kwargs):
        return []

    resolved_principals: list[object] = []

    async def _resolve(tenant_id, model, *, task, principal=None, allow_fallback=True, require_vision=False):
        resolved_principals.append(principal)
        return SimpleNamespace(model=model or "openai/gpt-5.4", policy=SimpleNamespace(mode="platform"))

    monkeypatch.setattr(execution, "get_agent_by_id", AsyncMock(return_value=agent))
    monkeypatch.setattr(request_context, "is_tenant_admin_principal", AsyncMock(return_value=False))
    monkeypatch.setattr(agent_prewarm, "load_prompt_configs", _load_prompt_configs)
    monkeypatch.setattr(agent_prewarm, "load_db_prompt_blocks", _load_db_prompt_blocks)
    monkeypatch.setattr(agent_prewarm, "resolve_tenant_model", _resolve)
    monkeypatch.setattr(
        "agentflow_core.settings.run_preferences.load_user_settings",
        AsyncMock(return_value=user_settings_fixture()),
    )

    return resolved_principals
