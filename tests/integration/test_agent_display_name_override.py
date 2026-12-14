"""The tenant display-name override is part of the agent: read on list/detail, written through ``PATCH /agents``."""

from contextlib import asynccontextmanager
from uuid import uuid4

from pydantic import ValidationError
import pytest
from sqlalchemy import text

from app.api_errors import ApiError
from app.endpoints import agents
from app.endpoints.principal_guards import AGENT_IDENTITY_WRITE_SCOPE, MACHINE_TENANT_ADMIN_SCOPE
from framework.bootstrap import tenant_bootstrap
from framework.bootstrap.database_registry import DatabaseBackedRegistry
from framework.bootstrap.tenant_bootstrap import BootstrapResult
from framework.database.connection import get_database
from framework.database.migration_models import Agent
from framework.settings.tenant_config_store import get_agent_display_name_overrides
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@asynccontextmanager
async def display_fixture(tenant, monkeypatch):
    async def converged(_db):
        return BootstrapResult()

    monkeypatch.setattr(tenant_bootstrap, "bootstrap_tenant", converged)
    registry = DatabaseBackedRegistry()
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    db = await get_database()
    main_id, agent_id = str(uuid4()), str(uuid4())
    name = f"Projection{uuid4().hex[:8]}Agent"
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET archived_at = now()"))
        session.add(Agent(id=main_id, name="MainAgent", is_system_agent=True, retrieval_mode="automatic"))
        session.add(
            Agent(
                id=agent_id,
                name=name,
                description="Display-name fixture",
                is_system_agent=False,
                extra_metadata={"label": "Display label"},
            )
        )
        await session.commit()

    def principal(*scopes: str):
        return authenticated_principal_fixture(user_id=f"display-{uuid4()}", tenant_name=tenant, token_scopes=scopes)

    try:
        yield agent_id, name, principal
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [main_id, agent_id]})
            await session.execute(
                text("UPDATE tenant_config SET agent_display_names = agent_display_names - CAST(:names AS text[])"),
                {"names": [name, "MainAgent"]},
            )
            await session.commit()


def _names(agent) -> tuple[str, str, str | None]:
    return agent.display_name, agent.default_display_name, agent.display_name_override


async def test_identity_scope_sets_and_clears_the_override_seen_on_list_and_detail(processing_tenant, monkeypatch):
    async with display_fixture(processing_tenant, monkeypatch) as (agent_id, name, principal):
        writer = principal(AGENT_IDENTITY_WRITE_SCOPE)
        reader = principal()
        assert _names(await agents.get_agent(agent_id, reader)) == ("Display label Agent", "Display label Agent", None)

        updated = await agents.update_agent(
            agent_id, agents.AgentUpdateRequest(display_name_override="  Acme Copilot "), writer
        )
        assert _names(updated) == ("Acme Copilot", "Display label Agent", "Acme Copilot")
        assert (await get_agent_display_name_overrides())[name] == "Acme Copilot"
        (listed,) = [agent for agent in await agents.list_agents(reader) if agent.id == agent_id]
        assert _names(listed) == ("Acme Copilot", "Display label Agent", "Acme Copilot")

        cleared = await agents.update_agent(agent_id, agents.AgentUpdateRequest(display_name_override=None), writer)
        assert _names(cleared) == ("Display label Agent", "Display label Agent", None)
        assert name not in await get_agent_display_name_overrides()


async def test_admin_sets_the_override_and_a_rejected_agent_update_leaves_it_unchanged(processing_tenant, monkeypatch):
    async with display_fixture(processing_tenant, monkeypatch) as (agent_id, name, principal):
        admin = principal(MACHINE_TENANT_ADMIN_SCOPE)
        updated = await agents.update_agent(
            agent_id, agents.AgentUpdateRequest(display_name_override="Research Lead"), admin
        )
        assert updated.display_name_override == "Research Lead"

        main_id = next(agent.id for agent in await agents.list_agents(admin) if agent.name == "MainAgent")
        with pytest.raises(ApiError) as exc:
            await agents.update_agent(
                main_id, agents.AgentUpdateRequest(display_name_override="Renamed", name="Renamed"), admin
            )
        assert (exc.value.status_code, exc.value.code) == (409, "agent_system_readonly")
        overrides = await get_agent_display_name_overrides()
        assert ("MainAgent" in overrides, overrides[name]) == (False, "Research Lead")


@pytest.mark.parametrize(
    ("scopes", "body"),
    [
        ((), {"display_name_override": "Acme Copilot"}),
        ((AGENT_IDENTITY_WRITE_SCOPE,), {"display_name_override": "Acme Copilot", "description": "Escalated"}),
    ],
)
async def test_other_callers_cannot_change_an_agent_they_did_not_create(processing_tenant, monkeypatch, scopes, body):
    async with display_fixture(processing_tenant, monkeypatch) as (agent_id, name, principal):
        for target, expected in (
            (agent_id, (403, "agent_configuration_forbidden")),
            (str(uuid4()), (404, "agent_not_found")),
        ):
            with pytest.raises(ApiError) as exc:
                await agents.update_agent(target, agents.AgentUpdateRequest(**body), principal(*scopes))
            assert (exc.value.status_code, exc.value.code) == expected
        assert name not in await get_agent_display_name_overrides()


def test_a_blank_override_is_rejected_instead_of_clearing():
    with pytest.raises(ValidationError, match="send null to clear it"):
        agents.AgentUpdateRequest(display_name_override="   ")
