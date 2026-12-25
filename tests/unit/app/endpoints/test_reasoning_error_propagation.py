from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.agents import configuration_service as agent_configuration_service
from agentflow_core.app.endpoints import agents
from agentflow_core.llm.reasoning import ReasoningNotSupportedError
from tests.fixtures.principals import authenticated_principal_fixture


class _SessionContext:
    def __init__(self, session: object) -> None:
        self.session = session

    async def __aenter__(self) -> object:
        return self.session

    async def __aexit__(self, *_exc_info: object) -> None:
        return None


def _custom_agent() -> SimpleNamespace:
    return SimpleNamespace(
        is_system_agent=False, is_active=True, llm_config={}, metadata={}, name="agent", tenant_configurable_llm=False
    )


async def test_agent_update_preserves_typed_reasoning_error_from_database_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agentflow_core.agents.configuration_service.AgentDefinitionStore", lambda db: db)
    error = ReasoningNotSupportedError("the selected model cannot honor this reasoning intent")

    class _Session:
        execute = AsyncMock()

        async def commit(self) -> None:
            raise AssertionError("failed configuration must not commit")

    async def raise_from_update(*_args: object, **_kwargs: object) -> None:
        raise error

    db = SimpleNamespace(
        get_agent=AsyncMock(return_value=_custom_agent()),
        async_session_factory=lambda: _SessionContext(_Session()),
    )
    monkeypatch.setattr(
        agent_configuration_service.AgentCatalogStore, "update_agent_configuration_in_session", raise_from_update
    )
    monkeypatch.setattr(agent_configuration_service, "get_database", AsyncMock(return_value=db))

    with pytest.raises(ReasoningNotSupportedError) as exc_info:
        await agent_configuration_service.AgentConfigurationService.update_agent("agent", {"description": "Updated"})

    assert exc_info.value is error


async def test_agent_update_route_preserves_typed_reasoning_error(monkeypatch: pytest.MonkeyPatch) -> None:
    error = ReasoningNotSupportedError("the selected model cannot honor this reasoning intent")
    admin = authenticated_principal_fixture(
        user_id="agent-admin", tenant_name="contoso", token_scopes=("agentflow:admin",)
    )

    async def raise_from_update(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(
        agents,
        "load_visible_agent_config",
        AsyncMock(return_value=SimpleNamespace(id="a", name="A", created_by_user_id=None)),
    )
    monkeypatch.setattr(agents.AgentConfigurationService, "update_agent", raise_from_update)

    with pytest.raises(ReasoningNotSupportedError) as exc_info:
        await agents.update_agent("a", agents.AgentUpdateRequest(description="Updated"), admin)

    assert exc_info.value is error
