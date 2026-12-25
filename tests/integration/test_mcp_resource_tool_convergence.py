"""Agents that can call an MCP server converge the tools that read its resources.

Fails when assigning an MCP-server tool, through either the single-tool enable
path or a full tool snapshot, leaves the agent without ``list_mcp_resources`` and
``read_mcp_resource``; when non-MCP assignments pull them in; or when a tool name
passed where a tool ID belongs reaches PostgreSQL as a malformed UUID.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from agentflow_core.agent_tool_requirements import sync_agent_tool_requirements
from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_assignments
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_database, set_current_tenant
from agentflow_core.database.migration_models import Agent
from agentflow_core.mcp.service import McpService
from agentflow_core.tool_catalog import MCP_RESOURCE_TOOL_NAMES
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]

TENANT = os.getenv("TENANT", "contoso")


@dataclass(frozen=True)
class _Fixture:
    agent_id: str
    mcp_tool_id: str
    mcp_tool_name: str
    plain_tool_id: str


@pytest.fixture
async def fixture() -> AsyncIterator[_Fixture]:
    set_current_tenant(TENANT)
    database = await get_database()
    suffix = uuid4().hex[:10]
    agent_id = f"mcp-convergence-{suffix}"
    async with database.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"McpConvergence{suffix}", is_system_agent=False))
        await session.commit()
    server = await McpService.create_server(
        name=f"convergence_{suffix}",
        display_name=f"Convergence {suffix}",
        endpoint_url=f"https://convergence-{suffix}.example.com/mcp",
    )
    imported = await ToolService.create_mcp_tool(
        user_id=canonical_test_user_id("svc|mcp-convergence", kind="service"),
        name=f"mcp_convergence_{suffix}_search",
        description="Search",
        require_approval=False,
        mcp_config={
            "server_id": server.id,
            "remote_tool_name": "search",
            "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
            "output_schema": None,
            "tool_digest": "a" * 64,
            "catalog_status": "active",
        },
    )
    await ToolService.set_tool_available(imported.id, True)
    plain = await ToolService.get_tool_by_name("get_cached_result")
    assert plain is not None and plain.available
    try:
        yield _Fixture(agent_id=agent_id, mcp_tool_id=imported.id, mcp_tool_name=imported.name, plain_tool_id=plain.id)
    finally:
        await McpService.delete_server(server.id)
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM agent_tools WHERE agent_id = :agent_id"), {"agent_id": agent_id})
            await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
            await session.commit()
        set_current_tenant(None)


async def _assigned_names(agent_id: str) -> set[str]:
    snapshots = await get_active_agent_tool_assignments(await get_database(), [agent_id])
    return set(snapshots[agent_id].tool_names) if agent_id in snapshots else set()


async def _resource_tool_ids() -> set[str]:
    ids = set()
    for name in MCP_RESOURCE_TOOL_NAMES:
        tool = await ToolService.get_tool_by_name(name)
        assert tool is not None and tool.available, name
        ids.add(tool.id)
    return ids


@pytest.mark.asyncio
async def test_enabling_one_mcp_tool_converges_the_resource_tools(fixture: _Fixture) -> None:
    database = await get_database()

    await AgentCatalogStore(database).assign_tool_to_agent(fixture.agent_id, fixture.plain_tool_id)
    await sync_agent_tool_requirements(database, agent_ids=[fixture.agent_id])
    assert not set(MCP_RESOURCE_TOOL_NAMES) & await _assigned_names(fixture.agent_id)

    # Assigning an MCP-server tool converges its resource readers in the same write.
    await AgentCatalogStore(database).assign_tool_to_agent(fixture.agent_id, fixture.mcp_tool_id)
    converged = await _assigned_names(fixture.agent_id)
    assert {fixture.mcp_tool_name, *MCP_RESOURCE_TOOL_NAMES} <= converged

    await sync_agent_tool_requirements(database, agent_ids=[fixture.agent_id])
    assert await _assigned_names(fixture.agent_id) == converged


@pytest.mark.asyncio
async def test_tool_snapshots_add_resource_tools_only_with_an_mcp_tool(fixture: _Fixture) -> None:
    database = await get_database()
    resource_tool_ids = await _resource_tool_ids()

    async with database.async_session_factory() as session:
        await AgentCatalogStore(database).replace_agent_assignments_in_session(
            session, fixture.agent_id, tool_ids=[fixture.plain_tool_id]
        )
        await session.commit()
    assert not set(MCP_RESOURCE_TOOL_NAMES) & await _assigned_names(fixture.agent_id)

    async with database.async_session_factory() as session:
        await AgentCatalogStore(database).replace_agent_assignments_in_session(
            session, fixture.agent_id, tool_ids=[fixture.plain_tool_id, fixture.mcp_tool_id]
        )
        await session.commit()
    assignments = (await get_active_agent_tool_assignments(database, [fixture.agent_id]))[fixture.agent_id]
    assert resource_tool_ids <= set(assignments.tool_ids)


@pytest.mark.asyncio
async def test_tool_lookup_by_name_where_an_id_belongs_is_not_found(fixture: _Fixture) -> None:
    assert await ToolService.get_tool(fixture.mcp_tool_name) is None
    # IDs arrive both as strings and as driver UUID objects read back from other rows.
    for tool_id in (fixture.mcp_tool_id, UUID(fixture.mcp_tool_id)):
        found = await ToolService.get_tool(tool_id)
        assert found is not None and found.name == fixture.mcp_tool_name
