"""Server assignment authority, bulk import assignment and resource-only MCP access."""

from __future__ import annotations

from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy import event, text

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import integration_assignments
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.migration_models import Agent
from agentflow_core.mcp.client import DiscoveredMcpTool, McpDiscoveryResult
from agentflow_core.mcp.server_assignment import (
    assign_integration_to_agent,
    list_assigned_mcp_server_ids,
    load_assigned_mcp_server,
)
from agentflow_core.mcp.service import McpService
from agentflow_core.tools.discovery import import_tool_modules
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def _seed_tools():
    import_tool_modules()
    await create_tenant_tool_state().sync_system_tools_to_db(await get_database())


async def _agent(owner: str) -> str:
    ident = str(uuid4())
    async with get_async_session() as session, session.begin():
        session.add(Agent(id=ident, name=f"Assignment{uuid4().hex}", created_by_user_id=owner, is_system_agent=False))
    return ident


async def _server(count: int):
    server = await McpService.create_server(
        name=f"assigned_{uuid4().hex[:12]}",
        display_name="Assigned fixture",
        endpoint_url="https://assignment.example.com/mcp",
    )
    tools = [
        DiscoveredMcpTool(f"read_{i}", f"Read {i}", "Read", {"type": "object"}, None, "a" * 64) for i in range(count)
    ]
    discovery = McpDiscoveryResult(server.name, "1", "2025-11-25", tools, "b" * 64)
    await McpService.update_server_catalog(server.id, discovery=discovery, expected_server=server)
    return await McpService.get_server(server.id), discovery


async def test_server_assignment_is_bulk_preserves_user_overrides_and_has_constant_query_count(owned_tenant):
    await _seed_tools()
    db = await get_database()
    owner = authenticated_principal_fixture(user_id="assignment-owner", tenant_name=owned_tenant).user_id
    counts = []
    for size in (1, 24):
        agent = await _agent(owner)
        server, discovery = await _server(size)
        await McpService.import_catalog_tools(server=server, created_by_user_id=owner)
        statements = []

        def record(_conn, _cursor, statement, _params, _context, _many, statements=statements):
            statements.append(statement)

        event.listen(db.engine.sync_engine, "before_cursor_execute", record)
        try:
            names = await assign_integration_to_agent(
                agent_id=agent, server_id=server.id, actor_user_id=owner, is_admin=False
            )
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", record)
        counts.append(len(statements))
        assert len(names) == size
        assert await list_assigned_mcp_server_ids([agent]) == {agent: {server.id}}
        assert (await load_assigned_mcp_server(agent, server_name=server.name)).id == server.id
        assert sum("INSERT INTO agent_tools" in statement for statement in statements) <= 2
        target = await ToolService.get_tool_by_name(names[0])
        async with get_async_session() as session, session.begin():
            await session.execute(
                text(
                    "UPDATE agent_tools SET config=jsonb_build_object('require_approval',false),archived_at = "
                    "now() WHERE agent_id=:agent AND tool_id=:tool"
                ),
                {"agent": agent, "tool": target.id},
            )
        await assign_integration_to_agent(agent_id=agent, server_id=server.id, actor_user_id=owner, is_admin=False)
        async with get_async_session() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT config,(archived_at IS NULL) AS is_active FROM agent_tools WHERE "
                        "agent_id=:agent AND tool_id=:tool"
                    ),
                    {"agent": agent, "tool": target.id},
                )
            ).one()
        assert (row.config, row.is_active) == ({"require_approval": False}, False)
    assert counts[0] == counts[1]


@pytest.mark.parametrize("entry_route", [True, False])
async def test_owner_adds_installed_server_member_is_denied_and_audit_is_atomic(owned_tenant, entry_route):
    await _seed_tools()
    owner = authenticated_principal_fixture(user_id="assignment-owner", tenant_name=owned_tenant)
    outsider = authenticated_principal_fixture(user_id="assignment-outsider", tenant_name=owned_tenant)
    agent = await _agent(owner.user_id)
    unrelated = await _agent(owner.user_id)
    server, _ = await _server(2)
    app = FastAPI()
    app.include_router(integration_assignments.router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    principal = outsider
    app.dependency_overrides[get_current_user] = lambda: principal
    path = (
        f"/api/v1/agents/{agent}/integrations/mcp:{server.id}:add"
        if entry_route
        else f"/api/v1/agents/{agent}/mcp-servers/{server.id}:add"
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.test") as client:
        forbidden = await client.post(path)
        assert forbidden.status_code == 403
        assert forbidden.json()["code"] == "integration_assignment_denied"
        assert await list_assigned_mcp_server_ids([agent, unrelated]) == {agent: set(), unrelated: set()}
        principal = owner
        added = await client.post(path)
        assert added.status_code == 200, added.text
        assert added.json()["server_id"] == server.id
        assert len(added.json()["assigned_tool_names"]) == 2
        assert await list_assigned_mcp_server_ids([agent, unrelated]) == {agent: {server.id}, unrelated: set()}
    async with get_async_session() as session:
        audit = (
            await session.execute(
                text(
                    'SELECT actor_user_id,"after" FROM admin_audit_events '
                    "WHERE resource_id=:agent AND action='agent.integration.add'"
                ),
                {"agent": agent},
            )
        ).one()
    assert audit.actor_user_id == owner.user_id
    assert audit.after["server_id"] == server.id


async def test_resource_only_oauth_assignment_appears_in_my_connections_without_loading_secrets(owned_tenant):
    from agentflow_core.agents.mcp_user_connections import list_user_connections

    await _seed_tools()
    principal = authenticated_principal_fixture(user_id="resource-member", tenant_name=owned_tenant)
    user = principal.user_id
    agent = await _agent(user)
    server = await McpService.create_server(
        name=f"oauth_resources_{uuid4().hex[:8]}",
        display_name="OAuth resources",
        endpoint_url="https://resources.example.com/mcp",
        auth_type="oauth",
    )
    assert await list_user_connections(principal) == []
    await assign_integration_to_agent(agent_id=agent, server_id=server.id, actor_user_id=user, is_admin=False)
    [connection] = await list_user_connections(principal)
    assert (connection.server_id, connection.status, connection.credential_id) == (server.id, "not_connected", None)
    async with get_async_session() as session, session.begin():
        await session.execute(text("UPDATE agent_mcp_servers SET archived_at=now() WHERE agent_id=:id"), {"id": agent})
    assert await list_user_connections(principal) == []


async def test_connection_add_assigns_only_declared_provider_tools_to_requested_agent(owned_tenant, monkeypatch):
    from agentflow_core.bundled.connection_providers.notion.provider import PROVIDER
    from agentflow_core.provider_catalog.integrations import CONNECTION_PROVIDERS

    monkeypatch.setitem(CONNECTION_PROVIDERS, "notion", PROVIDER)
    __import__("agentflow_core.bundled.connection_providers.notion.tools")
    await _seed_tools()
    owner = authenticated_principal_fixture(user_id="connection-owner", tenant_name=owned_tenant)
    agent = await _agent(owner.user_id)
    unrelated = await _agent(owner.user_id)
    app = FastAPI()
    app.include_router(integration_assignments.router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[get_current_user] = lambda: owner
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.test") as client:
        response = await client.post(f"/api/v1/agents/{agent}/integrations/connection:notion:add")
    assert response.status_code == 200, response.text
    expected = {binding.tool_name for binding in PROVIDER.tool_bindings}
    assert set(response.json()["assigned_tool_names"]) == expected
    assert response.json()["server_id"] is None
    async with get_async_session() as session:
        assigned = (
            await session.execute(
                text(
                    "SELECT a.agent_id,t.name FROM agent_tools a JOIN tools t ON t.id=a.tool_id WHERE "
                    "a.agent_id=ANY(CAST(:agents AS text[])) AND a.archived_at IS NULL AND "
                    "t.name=ANY(CAST(:names AS text[]))"
                ),
                {"agents": [agent, unrelated], "names": sorted(expected)},
            )
        ).all()
    assert {(row.agent_id, row.name) for row in assigned} == {(agent, name) for name in expected}


async def test_add_with_card_for_another_agent_rolls_back_assignments_and_audit(owned_tenant):
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.database.migration_models import IntegrationActionRequest

    await _seed_tools()
    owner = authenticated_principal_fixture(user_id="card-owner", tenant_name=owned_tenant)
    requested = await _agent(owner.user_id)
    card_agent = await _agent(owner.user_id)
    conversation = await ConversationService.create_conversation(owner_user_id=owner.user_id, agent_id=card_agent)
    server, _ = await _server(1)
    request_id = uuid4()
    entry = f"mcp:{server.id}"
    async with get_async_session() as session, session.begin():
        session.add(
            IntegrationActionRequest(
                id=request_id,
                conversation_id=conversation.id,
                agent_id=card_agent,
                user_id=owner.user_id,
                call_id="card-call",
                root_call_id="card-root",
                original_user_seq=1,
                topic="documents",
                trigger="user_asked",
                origin="suggestion",
                entries=[{"entry_id": entry}],
                action_context={},
            )
        )
    app = FastAPI()
    app.include_router(integration_assignments.router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[get_current_user] = lambda: owner
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.test") as client:
        response = await client.post(
            f"/api/v1/agents/{requested}/integrations/{entry}:add", json={"integration_action_id": f"ia_{request_id}"}
        )
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "integration_action_conflict"
    assert await list_assigned_mcp_server_ids([requested, card_agent]) == {requested: set(), card_agent: set()}
    async with get_async_session() as session:
        count = await session.scalar(
            text("SELECT count(*) FROM admin_audit_events WHERE resource_id=:id AND action='agent.integration.add'"),
            {"id": requested},
        )
        resolved = await session.scalar(
            text("SELECT resolved_at FROM integration_action_requests WHERE id=:id"), {"id": request_id}
        )
    assert count == 0
    assert resolved is None


async def test_pending_add_assigns_the_first_catalog_once_and_preserves_later_tool_choices(owned_tenant):
    await _seed_tools()
    user = authenticated_principal_fixture(user_id="pending-owner", tenant_name=owned_tenant).user_id
    first, second, unrelated = await _agent(user), await _agent(user), await _agent(user)
    server = await McpService.create_server(
        name=f"pending_{uuid4().hex[:8]}",
        display_name="Pending catalog",
        endpoint_url="https://pending.example.com/mcp",
        auth_type="oauth",
    )
    for agent in (first, second):
        assert (
            await assign_integration_to_agent(agent_id=agent, server_id=server.id, actor_user_id=user, is_admin=False)
            == []
        )
    async with get_async_session() as session:
        flags = (
            (
                await session.execute(
                    text("SELECT initial_import_pending FROM agent_mcp_servers WHERE server_id=CAST(:id AS uuid)"),
                    {"id": server.id},
                )
            )
            .scalars()
            .all()
        )
    assert flags == [True, True]
    initial = McpDiscoveryResult(
        server.name,
        "1",
        "2025-11-25",
        [DiscoveredMcpTool("read", "Read", "Read", {"type": "object"}, None, "a" * 64)],
        "b" * 64,
    )
    await McpService.update_server_catalog(server.id, discovery=initial, expected_server=server)
    [name] = await McpService.import_catalog_tools(server=server, created_by_user_id=user)
    async with get_async_session() as session, session.begin():
        assigned = (
            (
                await session.execute(
                    text(
                        "SELECT agent_id FROM agent_tools a JOIN tools t ON t.id=a.tool_id WHERE t.name=:name "
                        "AND a.archived_at IS NULL"
                    ),
                    {"name": name},
                )
            )
            .scalars()
            .all()
        )
        flags = (
            (
                await session.execute(
                    text("SELECT initial_import_pending FROM agent_mcp_servers WHERE server_id=CAST(:id AS uuid)"),
                    {"id": server.id},
                )
            )
            .scalars()
            .all()
        )
        assert set(assigned) == {first, second} and unrelated not in assigned
        assert flags == [False, False]
        await session.execute(
            text(
                "UPDATE agent_tools SET archived_at = now(), config=jsonb_build_object('require_approval',false) "
                "WHERE agent_id=:agent AND tool_id=(SELECT id FROM tools WHERE name=:name)"
            ),
            {"agent": first, "name": name},
        )
    from dataclasses import replace

    later = replace(
        initial,
        tools=[*initial.tools, DiscoveredMcpTool("write", "Write", "Write", {"type": "object"}, None, "c" * 64)],
    )
    await McpService.update_server_catalog(server.id, discovery=later, expected_server=server)
    [new_name] = await McpService.import_catalog_tools(server=server, created_by_user_id=user)
    async with get_async_session() as session:
        count = await session.scalar(
            text("SELECT count(*) FROM agent_tools a JOIN tools t ON t.id=a.tool_id WHERE t.name=:name"),
            {"name": new_name},
        )
        choice = (
            await session.execute(
                text(
                    "SELECT (a.archived_at IS NULL) AS is_active,config FROM agent_tools a JOIN tools t ON "
                    "t.id=a.tool_id WHERE a.agent_id=:agent AND t.name=:name"
                ),
                {"agent": first, "name": name},
            )
        ).one()
    assert count == 0
    assert (choice.is_active, choice.config) == (False, {"require_approval": False})


async def test_card_adds_uncatalogued_oauth_server_before_connecting_without_resolving_card(owned_tenant):
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.database.migration_models import IntegrationActionRequest

    await _seed_tools()
    owner = authenticated_principal_fixture(user_id="first-connect-owner", tenant_name=owned_tenant)
    agent = await _agent(owner.user_id)
    conversation = await ConversationService.create_conversation(owner_user_id=owner.user_id, agent_id=agent)
    server = await McpService.create_server(
        name=f"connect_{uuid4().hex[:8]}",
        display_name="First connection",
        endpoint_url="https://first-connect.example.com/mcp",
        auth_type="oauth",
    )
    request_id = uuid4()
    entry = f"mcp:{server.id}"
    async with get_async_session() as session, session.begin():
        session.add(
            IntegrationActionRequest(
                id=request_id,
                conversation_id=conversation.id,
                agent_id=agent,
                user_id=owner.user_id,
                call_id="first-connect-call",
                root_call_id="first-connect-root",
                original_user_seq=1,
                topic="documents",
                trigger="user_asked",
                origin="suggestion",
                entries=[{"entry_id": entry}],
                action_context={},
            )
        )
    app = FastAPI()
    app.include_router(integration_assignments.router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[get_current_user] = lambda: owner
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.test") as client:
        response = await client.post(
            f"/api/v1/agents/{agent}/integrations/{entry}:add", json={"integration_action_id": f"ia_{request_id}"}
        )
    assert response.status_code == 200, response.text
    assert response.json()["completion_status"] == "not_connected"
    assert response.json()["assigned_tool_names"] == []
    assert await list_assigned_mcp_server_ids([agent]) == {agent: {server.id}}
    async with get_async_session() as session:
        pending = await session.scalar(
            text(
                "SELECT initial_import_pending FROM agent_mcp_servers "
                "WHERE agent_id=:agent AND server_id=CAST(:server AS uuid)"
            ),
            {"agent": agent, "server": server.id},
        )
        resolved = await session.scalar(
            text("SELECT resolved_at FROM integration_action_requests WHERE id=:id"), {"id": request_id}
        )
    assert pending is True
    assert resolved is None


async def test_initial_import_convergence_and_tool_execution_share_lock_order(owned_tenant, monkeypatch):
    import asyncio

    from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_assignments
    import agentflow_core.catalog.execution_guard as guard_module
    import agentflow_core.database.catalog_locks as locks_module
    from agentflow_core.mcp import service as service_module

    await _seed_tools()
    owner = authenticated_principal_fixture(user_id="initial-lock-owner", tenant_name=owned_tenant).user_id
    agent = await _agent(owner)
    server = await McpService.create_server(
        name=f"initial_lock_{uuid4().hex[:10]}",
        display_name="Initial lock order",
        endpoint_url="https://initial-lock.example.com/mcp",
    )
    await assign_integration_to_agent(agent_id=agent, server_id=server.id, actor_user_id=owner, is_admin=False)
    discovery = McpDiscoveryResult(
        "fixture",
        "1",
        "2025-11-25",
        [DiscoveredMcpTool("read", "Read", "Read", {"type": "object"}, None, "a" * 64)],
        "b" * 64,
    )
    await McpService.update_server_catalog(server.id, discovery=discovery, expected_server=server)
    # A separately imported tool can already be assigned before the first bulk import
    # completes the explicit server assignment's initial tool set.
    tool = await McpService.import_tool(server_id=server.id, remote_tool_name="read", created_by_user_id=owner)
    await ToolService.set_tool_available(tool.id, True)
    db = await get_database()
    await AgentCatalogStore(db).assign_tool_to_agent(agent, tool.id)
    [snapshot] = (await get_active_agent_tool_assignments(db, [agent])).values()
    expected = dict(snapshot.tool_fingerprints)
    agent_locked = asyncio.Event()
    catalog_attempted = asyncio.Event()
    acquire = locks_module.acquire_locks
    agent_key = locks_module.agent_lock_key(agent)
    tool_key = locks_module.tool_lock_key(tool.name)

    async def guard_locks(session, keys):
        await acquire(session, [agent_key])
        agent_locked.set()
        await catalog_attempted.wait()
        await acquire(session, keys)

    async def catalog_locks(session, keys):
        keys = tuple(keys)
        if tool_key in keys and agent_key not in keys:
            await acquire(session, keys)
            catalog_attempted.set()
        else:
            catalog_attempted.set()
            await acquire(session, keys)

    monkeypatch.setattr(guard_module, "acquire_locks", guard_locks)
    monkeypatch.setattr(service_module, "acquire_locks", catalog_locks)

    async def execute():
        async with guard_module.execution_guard(
            agent_id=agent, tool_names=[tool.name], expected_tool_fingerprints=expected
        ):
            return "authorized"

    execution = asyncio.create_task(execute())
    await agent_locked.wait()
    importing = asyncio.create_task(McpService.import_catalog_tools(server=server, created_by_user_id=owner))
    try:
        async with asyncio.timeout(10):
            authorized, imported = await asyncio.gather(execution, importing)
        assert authorized == "authorized" and imported == []
        async with db.async_session_factory() as session:
            pending = await session.scalar(
                text(
                    "SELECT initial_import_pending FROM agent_mcp_servers "
                    "WHERE agent_id=:agent AND server_id=CAST(:server AS uuid)"
                ),
                {"agent": agent, "server": server.id},
            )
        assert pending is False
        [current] = (await get_active_agent_tool_assignments(db, [agent])).values()
        assert current.tool_fingerprints == snapshot.tool_fingerprints
    finally:
        for task in (execution, importing):
            if not task.done():
                task.cancel()
        await asyncio.gather(execution, importing, return_exceptions=True)


async def test_archived_server_grant_is_hidden_from_readers_and_reassigning_restores_it(
    _legacy_lifecycle_database, owned_tenant
):
    """Fails when a grant archived through ``archived_at`` still reaches a reader, when assigning the server again
    does not restore the same row, or when the legacy ``is_active`` stops following ``archived_at`` (CQ-093)."""
    from agentflow_core.mcp.initial_assignment import pending_initial_server_agents

    await _seed_tools()
    owner = "grant-owner"
    agent = await _agent(owner)
    # No catalog, so no MCP tool rows: the explicit grant is the agent's only route to the server.
    server = await McpService.create_server(
        name=f"archived_grant_{uuid4().hex[:8]}",
        display_name="Archived grant",
        endpoint_url="https://archived-grant.example.com/mcp",
    )

    async def readers() -> tuple[bool, set[str], list[str]]:
        async with get_async_session() as session:
            pending = await pending_initial_server_agents(session, server_id=str(server.id))
        return (
            await load_assigned_mcp_server(agent, server_id=str(server.id)) is not None,
            (await list_assigned_mcp_server_ids([agent]))[agent],
            pending,
        )

    async def stored() -> list[tuple[bool, bool]]:
        async with get_async_session() as session:
            rows = await session.execute(
                text("SELECT archived_at IS NULL, is_active FROM agent_mcp_servers WHERE agent_id=:id"), {"id": agent}
            )
            return [tuple(row) for row in rows]

    await assign_integration_to_agent(agent_id=agent, server_id=server.id, actor_user_id=owner, is_admin=False)
    assert await readers() == (True, {str(server.id)}, [agent])

    async with get_async_session() as session, session.begin():
        await session.execute(text("UPDATE agent_mcp_servers SET archived_at=now() WHERE agent_id=:id"), {"id": agent})
    assert await readers() == (False, set(), [])
    assert await stored() == [(False, False)]

    await assign_integration_to_agent(agent_id=agent, server_id=server.id, actor_user_id=owner, is_admin=False)
    assert await readers() == (True, {str(server.id)}, [agent])
    assert await stored() == [(True, True)]
