from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from fastapi import HTTPException
import pytest

from app.endpoints import tenant_settings
from tests.fixtures.principals import canonical_test_user_id

pytestmark = pytest.mark.unit

MAIN_AGENT_ID = str(uuid.uuid4())
RESEARCH_AGENT_ID = str(uuid.uuid4())
INACTIVE_AGENT_ID = str(uuid.uuid4())
ADMIN_USER_ID = canonical_test_user_id("auth0|admin")


@pytest.fixture(autouse=True)
def display_name_database(monkeypatch):
    @asynccontextmanager
    async def session_factory():
        yield object()

    async def database():
        return SimpleNamespace(async_session_factory=session_factory)

    monkeypatch.setattr(tenant_settings, "get_database", database)


class _FakeRegistry:
    def __init__(self) -> None:
        self.configs = [
            SimpleNamespace(id=MAIN_AGENT_ID, name="MainAgent", label="AI Agent"),
            SimpleNamespace(id=RESEARCH_AGENT_ID, name="ResearchAgent", label="Research"),
        ]

    async def list_active_agent_display_names(self, *, agent_id=None, session=None):
        return [config for config in self.configs if agent_id is None or config.id == agent_id]


@pytest.mark.asyncio
async def test_list_tenant_agent_display_name_settings_uses_configs_without_building_agents(monkeypatch) -> None:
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
                "id": MAIN_AGENT_ID,
                "name": "MainAgent",
                "default_display_name": "AI Agent",
                "override_display_name": "Acme Copilot",
            },
            {
                "id": RESEARCH_AGENT_ID,
                "name": "ResearchAgent",
                "default_display_name": "Research Agent",
                "override_display_name": None,
            },
        ]
    }


@pytest.mark.asyncio
async def test_get_tenant_agent_display_name_setting_uses_active_config(monkeypatch) -> None:
    monkeypatch.setattr(tenant_settings, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(
        tenant_settings,
        "get_agent_display_name_overrides",
        AsyncMock(return_value={"MainAgent": "Acme Copilot"}),
    )

    response = await tenant_settings.get_tenant_agent_display_name_setting(id=MAIN_AGENT_ID)

    assert response.model_dump() == {
        "id": MAIN_AGENT_ID,
        "name": "MainAgent",
        "default_display_name": "AI Agent",
        "override_display_name": "Acme Copilot",
    }


@pytest.mark.asyncio
async def test_get_tenant_agent_display_name_setting_rejects_inactive_agent(monkeypatch) -> None:
    monkeypatch.setattr(tenant_settings, "get_agent_registry", lambda: _FakeRegistry())

    with pytest.raises(HTTPException) as exc_info:
        await tenant_settings.get_tenant_agent_display_name_setting(id=INACTIVE_AGENT_ID)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == f"Agent with ID '{INACTIVE_AGENT_ID}' not found"


@pytest.mark.asyncio
async def test_put_tenant_agent_display_name_setting_persists_by_resolved_agent(monkeypatch) -> None:
    set_override = AsyncMock(return_value={"MainAgent": "Acme Copilot"})
    monkeypatch.setattr(tenant_settings, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(tenant_settings, "set_agent_display_name_override", set_override)
    monkeypatch.setattr(tenant_settings, "require_tenant_scope_or_admin_principal", AsyncMock())

    response = await tenant_settings.put_tenant_agent_display_name_setting(
        tenant_settings.TenantAgentDisplayNameUpdateRequest(display_name=" Acme Copilot "),
        id=MAIN_AGENT_ID,
        current_user=SimpleNamespace(user_id=ADMIN_USER_ID),
    )

    set_override.assert_awaited_once_with(
        "MainAgent",
        "Acme Copilot",
        updated_by=ADMIN_USER_ID,
    )
    assert response.model_dump() == {
        "id": MAIN_AGENT_ID,
        "name": "MainAgent",
        "default_display_name": "AI Agent",
        "override_display_name": "Acme Copilot",
    }


@pytest.mark.asyncio
async def test_put_tenant_agent_display_name_setting_clears_blank_override(monkeypatch) -> None:
    set_override = AsyncMock(return_value={})
    monkeypatch.setattr(tenant_settings, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(tenant_settings, "set_agent_display_name_override", set_override)
    monkeypatch.setattr(tenant_settings, "require_tenant_scope_or_admin_principal", AsyncMock())

    response = await tenant_settings.put_tenant_agent_display_name_setting(
        tenant_settings.TenantAgentDisplayNameUpdateRequest(display_name="   "),
        id=MAIN_AGENT_ID,
        current_user=SimpleNamespace(user_id=ADMIN_USER_ID),
    )

    set_override.assert_awaited_once_with(
        "MainAgent",
        None,
        updated_by=ADMIN_USER_ID,
    )
    assert response.model_dump() == {
        "id": MAIN_AGENT_ID,
        "name": "MainAgent",
        "default_display_name": "AI Agent",
        "override_display_name": None,
    }
