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

from framework.database.connection import get_database, set_current_tenant
from framework.database.migration_models import Agent
from framework.mcp.service import McpService
from framework.services.agent_resource_tool_requirements import (
    converge_agent_required_tools,
    resolve_agent_tool_snapshot,
)
from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments
from framework.services.tool_service import ToolService
from framework.tools.catalog import MCP_RESOURCE_TOOL_NAMES
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TENANT = os.getenv("TENANT", "syncly")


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
            "credential_scope_policy": "tenant_required",
            "catalog_status": "active",
        },
    )
    await ToolService.set_tool_active(imported.id, True)
    plain = await ToolService.get_tool_by_name("get_cached_result")
    assert plain is not None and plain.is_active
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
        assert tool is not None and tool.is_active, name
        ids.add(tool.id)
    return ids


@pytest.mark.asyncio
async def test_enabling_one_mcp_tool_converges_the_resource_tools(fixture: _Fixture) -> None:
    database = await get_database()

    await database.assign_tool_to_agent(fixture.agent_id, fixture.plain_tool_id)
    await converge_agent_required_tools(database, fixture.agent_id)
    assert await _assigned_names(fixture.agent_id) == {"get_cached_result"}

    await database.assign_tool_to_agent(fixture.agent_id, fixture.mcp_tool_id)
    await converge_agent_required_tools(database, fixture.agent_id)
    assert await _assigned_names(fixture.agent_id) == {
        "get_cached_result",
        fixture.mcp_tool_name,
        *MCP_RESOURCE_TOOL_NAMES,
    }

    await converge_agent_required_tools(database, fixture.agent_id)
    assert len(await _assigned_names(fixture.agent_id)) == 4


@pytest.mark.asyncio
async def test_tool_snapshots_add_resource_tools_only_with_an_mcp_tool(fixture: _Fixture) -> None:
    database = await get_database()
    resource_tool_ids = await _resource_tool_ids()

    async with database.async_session_factory() as session:
        without_mcp, _ = await resolve_agent_tool_snapshot(
            session,
            fixture.agent_id,
            requested_tool_ids=[fixture.plain_tool_id],
            requested_kb_ids=None,
            requested_skill_ids=None,
            requested_artifact_ids=None,
        )
        await session.rollback()
    async with database.async_session_factory() as session:
        with_mcp, _ = await resolve_agent_tool_snapshot(
            session,
            fixture.agent_id,
            requested_tool_ids=[fixture.plain_tool_id, fixture.mcp_tool_id],
            requested_kb_ids=None,
            requested_skill_ids=None,
            requested_artifact_ids=None,
        )
        await session.rollback()

    assert without_mcp == [fixture.plain_tool_id]
    assert with_mcp[:2] == [fixture.plain_tool_id, fixture.mcp_tool_id]
    assert set(with_mcp[2:]) == resource_tool_ids


@pytest.mark.asyncio
async def test_tool_lookup_by_name_where_an_id_belongs_is_not_found(fixture: _Fixture) -> None:
    assert await ToolService.get_tool(fixture.mcp_tool_name) is None
    # IDs arrive both as strings and as driver UUID objects read back from other rows.
    for tool_id in (fixture.mcp_tool_id, UUID(fixture.mcp_tool_id)):
        found = await ToolService.get_tool(tool_id)
        assert found is not None and found.name == fixture.mcp_tool_name
