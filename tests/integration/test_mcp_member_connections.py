"""Member MCP listing isolates credentials and stays constant-query as servers grow."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from agentflow_core.agents.mcp_user_connections import list_user_connections
from agentflow_core.app.endpoints.mcp_connections import list_mcp_connections
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_database, set_current_tenant
from agentflow_core.database.migration_models import Agent
from agentflow_core.mcp.service import McpService
from agentflow_core.tools.tool_service import ToolService
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]
TENANT = os.getenv("TENANT", "contoso")


async def test_member_list_is_secret_free_user_scoped_and_constant_query(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    set_current_tenant(TENANT)
    suffix = uuid4().hex[:10]
    caller = canonical_test_user_id(f"mcp-member-{suffix}")
    principal = authenticated_principal_fixture(user_id=caller, tenant_name=TENANT)
    other = canonical_test_user_id(f"mcp-other-{suffix}")
    db = await get_database()
    agent_id = f"mcp-member-{suffix}"
    servers = []
    try:
        async with db.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
            await session.commit()
        counts = []
        for index in range(4):
            server = await McpService.create_server(
                name=f"member_{suffix}_{index}",
                display_name=f"Member {index}",
                endpoint_url=f"https://member-{suffix}-{index}.example.com/mcp",
                auth_type="oauth",
            )
            servers.append(server)
            tool = await ToolService.create_mcp_tool(
                user_id=caller,
                name=f"mcp_member_{suffix}_{index}",
                description="Member test",
                mcp_config={
                    "server_id": server.id,
                    "remote_tool_name": "search",
                    "input_schema": {"type": "object"},
                    "output_schema": None,
                    "tool_digest": "a" * 64,
                    "catalog_status": "active",
                },
            )
            await ToolService.set_tool_available(tool.id, True)
            await AgentCatalogStore(db).assign_tool_to_agent(agent_id, tool.id)
            await McpService.upsert_credential(
                server_id=server.id,
                credential_scope="user",
                user_id=other,
                auth_type="oauth",
                payload={"tokens": {"access_token": "other-user-secret", "token_type": "Bearer"}},
            )
            if index == 0:
                own = await McpService.upsert_credential(
                    server_id=server.id,
                    credential_scope="user",
                    user_id=caller,
                    auth_type="oauth",
                    payload={"tokens": {"access_token": "own-secret", "token_type": "Bearer"}},
                )
            statements = []

            def record(_conn, _cursor, statement, _parameters, _context, _many, statements=statements):
                statements.append(statement)

            event.listen(db.engine.sync_engine, "before_cursor_execute", record)
            try:
                listed = await list_user_connections(principal)
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", record)
            counts.append(len(statements))
        assert counts == [1, 1, 1, 1]
        by_id = {connection.server_id: connection for connection in listed}
        assert by_id[servers[0].id].credential_id == own.id
        assert by_id[servers[0].id].status == "active"
        assert by_id[servers[1].id].credential_id is None
        assert by_id[servers[1].id].status == "not_connected"
        response = await list_mcp_connections(principal)
        serialized = [row.model_dump() for row in response]
        assert serialized == [
            {
                "server_id": row.server_id,
                "display_name": row.display_name,
                "credential_id": row.credential_id,
                "status": row.status,
            }
            for row in listed
        ]
        assert "secret" not in str(serialized)
        from agentflow_core.agents.agent_factory import AgentFactory
        from agentflow_core.bundled.agents.eval_improver_agent import EvalImproverAgent
        from tests.fixtures.admin_only_agent import declare_admin_only

        with monkeypatch.context() as restricted:
            declare_admin_only(restricted, EvalImproverAgent)
            restricted.setitem(AgentFactory._implementations, agent_id, EvalImproverAgent)
            visible = {row.server_id for row in await list_user_connections(principal)}
            assert visible & {server.id for server in servers} == {servers[0].id}
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE mcp_credentials SET status='pending_projection' WHERE id=:id"), {"id": own.id}
            )
        [connecting] = [row for row in await list_mcp_connections(principal) if row.server_id == servers[0].id]
        assert (connecting.status, connecting.credential_id) == ("connecting", own.id)
        async with db.async_session_factory() as session, session.begin():
            await session.execute(text("UPDATE mcp_credentials SET status='active' WHERE id=:id"), {"id": own.id})
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agent_tools SET archived_at = now() WHERE agent_id = :id"), {"id": agent_id}
            )
            await session.commit()
        retained = [row for row in await list_user_connections(principal) if row.server_id in {s.id for s in servers}]
        assert [(row.server_id, row.credential_id, row.status) for row in retained] == [
            (servers[0].id, own.id, "active")
        ]
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE mcp_servers SET available=false WHERE id=:id"), {"id": servers[0].id})
            await session.commit()
        [disabled] = [row for row in await list_user_connections(principal) if row.server_id == servers[0].id]
        assert (disabled.credential_id, disabled.status) == (own.id, "disabled")
        stored = await McpService.get_credential(server_id=servers[0].id, credential_id=own.id, user_id=caller)
        assert stored is not None and stored.status == "active"
        assert await McpService.delete_credential(server_id=servers[0].id, credential_id=own.id)
        assert not (
            {row.server_id for row in await list_user_connections(principal)} & {server.id for server in servers}
        )
    finally:
        for server in servers:
            await McpService.delete_server(server.id)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.commit()
        set_current_tenant(None)
        get_encryption_service.cache_clear()
