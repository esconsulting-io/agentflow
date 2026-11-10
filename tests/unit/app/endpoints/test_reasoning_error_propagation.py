from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints import agents
from framework.llm.model_registry import ReasoningNotSupportedError
from framework.services import subagent_service

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _SessionContext:
    def __init__(self, session: object) -> None:
        self.session = session

    async def __aenter__(self) -> object:
        return self.session

    async def __aexit__(self, *_exc_info: object) -> None:
        return None


def _custom_agent() -> SimpleNamespace:
    return SimpleNamespace(
        is_system_agent=False, llm_config={}, metadata={}, name="agent", tenant_configurable_llm=False
    )


@pytest.mark.asyncio
async def test_agent_update_preserves_typed_reasoning_error_from_llm_config_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = ReasoningNotSupportedError("the selected model cannot honor this reasoning intent")
    db = SimpleNamespace(get_agent=AsyncMock(return_value=_custom_agent()))

    def raise_from_merge(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(subagent_service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(subagent_service, "apply_llm_config_update", raise_from_merge)

    with pytest.raises(ReasoningNotSupportedError) as exc_info:
        await subagent_service.SubAgentService.update_agent("agent", {"llm_config": {"temperature": 0.2}})

    assert exc_info.value is error


@pytest.mark.asyncio
async def test_agent_update_preserves_typed_reasoning_error_from_database_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = ReasoningNotSupportedError("the selected model cannot honor this reasoning intent")

    class _Session:
        async def commit(self) -> None:
            raise AssertionError("failed configuration must not commit")

    async def raise_from_update(*_args: object, **_kwargs: object) -> None:
        raise error

    db = SimpleNamespace(
        get_agent=AsyncMock(return_value=_custom_agent()),
        async_session_factory=lambda: _SessionContext(_Session()),
        update_agent_configuration_in_session=raise_from_update,
    )
    monkeypatch.setattr(subagent_service, "get_database", AsyncMock(return_value=db))

    with pytest.raises(ReasoningNotSupportedError) as exc_info:
        await subagent_service.SubAgentService.update_agent("agent", {"description": "Updated"})

    assert exc_info.value is error


@pytest.mark.asyncio
async def test_agent_update_route_preserves_typed_reasoning_error(monkeypatch: pytest.MonkeyPatch) -> None:
    error = ReasoningNotSupportedError("the selected model cannot honor this reasoning intent")

    async def raise_from_update(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(agents, "_require_admin", AsyncMock())
    monkeypatch.setattr(agents, "load_assignment_agent", AsyncMock(return_value=SimpleNamespace(id="a", name="A")))
    monkeypatch.setattr(agents, "_detail", AsyncMock())
    monkeypatch.setattr(agents.SubAgentService, "update_agent", raise_from_update)

    with pytest.raises(ReasoningNotSupportedError) as exc_info:
        await agents.update_agent("a", agents.AgentUpdateRequest(description="Updated"), SimpleNamespace())

    assert exc_info.value is error
