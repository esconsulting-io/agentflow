"""Agent detail and config reads keep the registry's 503 contract on their metadata lease."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest
from sqlalchemy.exc import OperationalError

from app.endpoints import management
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.agents.sub_agent import SubAgent
from framework.models.agent_models import AgentConfig
from framework.services.agent_catalog_service import AgentCatalogEntry
from framework.services.agent_relationship_authority_service import ActiveSubAgentRelationship
from framework.services.agent_tool_assignment_service import ActiveAgentToolAssignments
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = pytest.mark.unit

AGENT_ID = "00000000-0000-0000-0000-0000000000a1"


class _LeaseDb:
    def __init__(self, failure: Exception) -> None:
        self.failure = failure
        self.open_leases = 0

    @asynccontextmanager
    async def async_session_factory(self):
        self.open_leases += 1
        try:
            yield SimpleNamespace(connection=AsyncMock())
        finally:
            self.open_leases -= 1

    async def get_knowledge_bases_by_agent_ids(self, _agent_ids, **_kwargs):
        raise self.failure


def _wire(monkeypatch, failure: Exception, *, phase: str = "snapshot") -> _LeaseDb:
    db = _LeaseDb(failure)

    async def get_database():
        return db

    async def entry(agent_id, **_kwargs):
        return AgentCatalogEntry(
            config=AgentConfig(id=agent_id, name="custom_agent", is_system_agent=False), implementation=SubAgent
        )

    async def failing_read(_db, _agent_ids, **_kwargs):
        raise failure

    monkeypatch.setattr(management, "get_database", get_database)
    monkeypatch.setattr(management, "get_active_agent_catalog_entry", entry)
    monkeypatch.setattr(management, "get_active_agent_tool_assignments", failing_read)
    if phase == "availability":
        assignments = ActiveAgentToolAssignments(agent_id=AGENT_ID, agent_name="custom_agent")

        async def tool_assignments(*_args, **_kwargs):
            return {AGENT_ID: assignments}

        async def resources(*_args, **_kwargs):
            return [], [], [], [], assignments

        async def children(*_args, **_kwargs):
            return {AGENT_ID: (ActiveSubAgentRelationship("child", "SlackAgent", "fixture"),)}

        async def overrides(**_kwargs):
            return {}

        async def unavailable(*_args, **_kwargs):
            assert db.open_leases == 0
            raise failure

        monkeypatch.setattr(management, "get_active_agent_tool_assignments", tool_assignments)
        monkeypatch.setattr(management, "_load_agent_resource_assignments", resources)
        monkeypatch.setattr(management, "get_active_sub_agent_relationships", children)
        monkeypatch.setattr(management, "get_agent_display_name_overrides", overrides)
        monkeypatch.setattr(management, "agent_available_for_integrations", unavailable)
        monkeypatch.setattr(management, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)
    return db


def _principal():
    return authenticated_principal_fixture(user_id="reader", tenant_name="tenant", token_scopes=("agentflow:admin",))


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [management.get_agent_info, management.get_agent_config])
@pytest.mark.parametrize("phase", ["snapshot", "availability"])
@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (OperationalError("SELECT 1", {}, Exception("connection was closed")), "could not load"),
        (ValueError("agent_tools.config must be a JSON object"), "could not build"),
    ],
)
async def test_follow_up_read_failures_stay_registry_unavailable(monkeypatch, route, phase, failure, message):
    db = _wire(monkeypatch, failure, phase=phase)

    with pytest.raises(AgentRegistryUnavailable) as raised:
        await route(AGENT_ID, _principal())

    assert message in str(raised.value)
    assert (raised.value.operation, raised.value.agent_id) == ("get_agent_by_id", AGENT_ID)
    assert raised.value.__cause__ is failure
    assert db.open_leases == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [management.get_agent_info, management.get_agent_config])
async def test_not_found_passes_through_the_lease_unchanged(monkeypatch, route):
    db = _wire(monkeypatch, RuntimeError("unused"))

    async def missing(agent_id, **_kwargs):
        raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")

    monkeypatch.setattr(management, "get_active_agent_catalog_entry", missing)

    with pytest.raises(HTTPException) as raised:
        await route(AGENT_ID, _principal())

    assert raised.value.status_code == 404
    assert db.open_leases == 0
