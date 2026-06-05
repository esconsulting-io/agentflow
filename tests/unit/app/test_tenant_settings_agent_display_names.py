from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints import tenant_settings

pytestmark = pytest.mark.unit


class _FakeRegistry:
    def __init__(self) -> None:
        self.configs = [
            SimpleNamespace(id="agent-main", name="MainAgent"),
            SimpleNamespace(id="agent-research", name="ResearchAgent"),
        ]
        self.agents = {
            "agent-main": SimpleNamespace(name="MainAgent", label="AI Agent"),
            "agent-research": SimpleNamespace(name="ResearchAgent", label="Research"),
        }

    async def list_active_agents(self, include_system_agents: bool = True):  # noqa: FBT001, FBT002
        assert include_system_agents is True
        return self.configs

    async def get_agent_by_id(self, agent_id: str, use_cache: bool = True):  # noqa: FBT001, FBT002
        assert use_cache is True
        return self.agents[agent_id]


@pytest.mark.asyncio
async def test_list_tenant_agent_display_name_settings_returns_defaults_and_overrides(monkeypatch) -> None:
    monkeypatch.setattr(tenant_settings, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(
        tenant_settings,
        "get_agent_display_name_overrides",
        AsyncMock(return_value={"MainAgent": "Acme Copilot"}),
    )

    response = await tenant_settings.list_tenant_agent_display_name_settings()

    assert response.model_dump() == {
        "agents": [
            {
                "id": "agent-main",
                "name": "MainAgent",
                "default_display_name": "AI Agent",
                "override_display_name": "Acme Copilot",
            },
            {
                "id": "agent-research",
                "name": "ResearchAgent",
                "default_display_name": "Research Agent",
                "override_display_name": None,
            },
        ]
    }


@pytest.mark.asyncio
async def test_put_tenant_agent_display_name_setting_persists_by_resolved_agent(monkeypatch) -> None:
    agent = SimpleNamespace(name="MainAgent", label="AI Agent")
    set_override = AsyncMock(return_value={"MainAgent": "Acme Copilot"})
    monkeypatch.setattr(tenant_settings, "get_agent_by_id", AsyncMock(return_value=agent))
    monkeypatch.setattr(tenant_settings, "set_agent_display_name_override", set_override)
    monkeypatch.setattr(tenant_settings, "require_tenant_admin_principal", AsyncMock())

    response = await tenant_settings.put_tenant_agent_display_name_setting(
        tenant_settings.TenantAgentDisplayNameUpdateRequest(display_name=" Acme Copilot "),
        id="agent-main",
        current_user=SimpleNamespace(auth0_user_id="auth0|admin"),
    )

    set_override.assert_awaited_once_with(
        "MainAgent",
        "Acme Copilot",
        updated_by="auth0|admin",
    )
    assert response.model_dump() == {
        "id": "agent-main",
        "name": "MainAgent",
        "default_display_name": "AI Agent",
        "override_display_name": "Acme Copilot",
    }


@pytest.mark.asyncio
async def test_put_tenant_agent_display_name_setting_clears_blank_override(monkeypatch) -> None:
    agent = SimpleNamespace(name="MainAgent", label="AI Agent")
    set_override = AsyncMock(return_value={})
    monkeypatch.setattr(tenant_settings, "get_agent_by_id", AsyncMock(return_value=agent))
    monkeypatch.setattr(tenant_settings, "set_agent_display_name_override", set_override)
    monkeypatch.setattr(tenant_settings, "require_tenant_admin_principal", AsyncMock())

    response = await tenant_settings.put_tenant_agent_display_name_setting(
        tenant_settings.TenantAgentDisplayNameUpdateRequest(display_name="   "),
        id="agent-main",
        current_user=SimpleNamespace(auth0_user_id="auth0|admin"),
    )

    set_override.assert_awaited_once_with(
        "MainAgent",
        None,
        updated_by="auth0|admin",
    )
    assert response.model_dump() == {
        "id": "agent-main",
        "name": "MainAgent",
        "default_display_name": "AI Agent",
        "override_display_name": None,
    }
