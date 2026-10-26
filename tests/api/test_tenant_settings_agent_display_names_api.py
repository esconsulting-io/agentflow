from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints import tenant_settings
from app.endpoints.shared import set_agent_registry
from app.middleware.auth0_middleware import get_current_user
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.database import connection
from framework.database.connection import set_current_tenant
from framework.models.agent_models import AgentConfig
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.api


@pytest.fixture(autouse=True)
def display_name_database(monkeypatch):
    @asynccontextmanager
    async def session_factory():
        yield object()

    async def database():
        return SimpleNamespace(async_session_factory=session_factory)

    monkeypatch.setattr(tenant_settings, "get_database", database)


class _ConfigOnlyRegistry:
    def __init__(self, agent: AgentConfig) -> None:
        self.agent = agent

    async def list_active_agent_display_names(self, *, agent_id=None, session=None):
        return [self.agent] if agent_id is None or self.agent.id == agent_id else []


@pytest.mark.asyncio
async def test_display_name_list_does_not_build_runtime_agents(monkeypatch) -> None:
    agent_id = str(uuid.uuid4())
    set_agent_registry(
        _ConfigOnlyRegistry(
            AgentConfig(
                id=agent_id,
                name="MainAgent",
                label="AI Agent",
            )
        )
    )
    set_current_tenant("syncly")
    monkeypatch.setattr(
        tenant_settings,
        "get_agent_display_name_overrides",
        AsyncMock(return_value={"MainAgent": "Acme Copilot"}),
    )
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|display-name-admin"),
        email="display-name-admin@example.com",
        tenant_name="syncly",
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/v1/tenant/agents/display-names")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        set_current_tenant(None)
        set_agent_registry(None)

    assert response.status_code == 200
    assert response.json() == {
        "agents": [
            {
                "id": agent_id,
                "name": "MainAgent",
                "default_display_name": "AI Agent",
                "override_display_name": "Acme Copilot",
            }
        ]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/v1/tenant/agents/display-names", "/api/v1/tenant/agents/agent-1/display-name"])
@pytest.mark.parametrize(
    "message", ["Tenant database instance cache is at capacity", "Tenant database registry is shutting down"]
)
async def test_display_name_reads_report_an_unobtainable_tenant_database_as_503(monkeypatch, path, message) -> None:
    async def unobtainable(_tenant):
        raise RuntimeError(message)

    monkeypatch.setattr(tenant_settings, "get_database", connection.get_database)
    monkeypatch.setattr(connection._tenant_database_registry, "get_or_create", unobtainable)
    set_agent_registry(DatabaseBackedRegistry())
    set_current_tenant("syncly")
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|display-name-admin"),
        email="display-name-admin@example.com",
        tenant_name="syncly",
    )

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
        ) as client:
            response = await client.get(path)
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        set_current_tenant(None)
        set_agent_registry(None)

    assert response.status_code == 503, response.text
    assert response.json() == {"detail": "Agent registry could not list active agents."}
