"""Global settings must not lose tools to deleted rows or hold leases while constructing tools."""

import json
import os
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from app.endpoints import management
from framework.database.connection import parse_database_url, set_current_tenant
from framework.database.postgresql import PostgreSQLDatabase
from framework.mcp import service as mcp_service
from framework.services import tool_service
from framework.tools.tool import Tool
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("count", [1, 50])
async def test_global_tools_filter_before_limit_and_release_before_runtime_projection(monkeypatch, count):
    db = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await db.initialize()
    prefix = "lease_" + uuid4().hex
    ids = [uuid4() for _ in range(count)]
    server_id = uuid4()

    async def database():
        return db

    async def allowed(*_args, **_kwargs):
        assert db.engine.sync_engine.pool.checkedout() == 0

    async def operation():
        return "fixture"

    tools = {f"{prefix}_{i}": Tool(name=f"{prefix}_{i}", description="Fixture", func=operation) for i in range(count)}

    def lookup(name):
        assert db.engine.sync_engine.pool.checkedout() == 0
        return tools.get(name)

    for module in (management, mcp_service, tool_service):
        monkeypatch.setattr(module, "get_database", database)
    monkeypatch.setattr(management, "_require_agent_control_plane_admin", allowed)
    monkeypatch.setattr(management, "_ensure_tool_catalog_for_settings", allowed)
    monkeypatch.setattr(management.tool_registry, "get_tool", lookup)
    monkeypatch.setattr(management.tool_registry, "list_all_tools", lambda: list(tools.values()))
    set_current_tenant(os.environ["TENANT"])
    engine = db.engine.sync_engine
    statements, checkouts = [], []

    def query(_conn, _cursor, statement, *_args):
        statements.append(statement)

    def checkout(*_args):
        checkouts.append(1)

    try:
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO tools (id,name,description,source,is_active,configuration) "
                    "VALUES (:id,:name,'Fixture','custom',true,'{}')"
                ),
                [{"id": ident, "name": f"{prefix}_{i}"} for i, ident in enumerate(ids)],
            )
            await session.execute(
                text(
                    "INSERT INTO tools (id,name,description,source,is_active,extra_metadata,created_at) "
                    "SELECT gen_random_uuid(), :prefix || '_deleted_' || n,'Deleted','custom',false,"
                    "CAST(:metadata AS jsonb),now()+interval '1 day' FROM generate_series(1,1001) n"
                ),
                {"prefix": prefix, "metadata": json.dumps({"inactive_reason": "deleted"})},
            )
            await session.commit()
        event.listen(engine, "before_cursor_execute", query)
        event.listen(engine, "checkout", checkout)
        result = await management.list_global_tools(
            include_disabled=True,
            current_user=authenticated_principal_fixture(user_id="auth0|lease", tenant_name=os.environ["TENANT"]),
        )
        assert {item.id for item in result} == {str(ident) for ident in ids}
        assert all(item.description == "Fixture" and item.enabled for item in result)
        assert len(statements) == 3 and len(checkouts) == 1
        assert engine.pool.checkedout() == 0
        statements.clear()
        checkouts.clear()
        summaries = await management.list_global_tool_summaries(
            include_disabled=True,
            current_user=authenticated_principal_fixture(user_id="auth0|lease", tenant_name=os.environ["TENANT"]),
        )
        assert [item.model_dump() for item in summaries] == [
            {key: getattr(item, key) for key in management.ToolSummary.model_fields} for item in result
        ]
        assert all("parameters" not in item.model_dump() for item in summaries)
        assert len(statements) == 2 and len(checkouts) == 1
        detail = await management.get_global_tool_detail(
            str(ids[0]),
            current_user=authenticated_principal_fixture(user_id="auth0|lease", tenant_name=os.environ["TENANT"]),
        )
        assert detail.parameters == result[0].parameters
        tools.clear()

        def forbidden(*_args, **_kwargs):
            raise AssertionError("An index read constructed a runtime tool")

        monkeypatch.setattr(management, "_runtime_tool_from_catalog_row", forbidden)
        cold_summaries = await management.list_global_tool_summaries(
            include_disabled=True,
            current_user=authenticated_principal_fixture(user_id="auth0|lease", tenant_name=os.environ["TENANT"]),
        )
        assert cold_summaries == summaries
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO mcp_servers "
                    "(id,name,display_name,endpoint_url,allowed_credential_scopes,default_credential_scope) "
                    "VALUES (:id,:name,'Fixture MCP','https://fixture.example/mcp',ARRAY['tenant'],'tenant')"
                ),
                {"id": server_id, "name": prefix},
            )
            await session.execute(
                text(
                    "INSERT INTO tools(id,name,description,source,is_active,configuration) "
                    "VALUES (:id,:name,'Fixture',:source,true,CAST(:config AS jsonb))"
                ),
                [
                    {
                        "id": uuid4(),
                        "name": prefix + "_mcp",
                        "source": "mcp_server",
                        "config": json.dumps(
                            {"mcp": {"server_id": str(server_id)}, "display_name": "MCP Label", "tags": ["mcp"]}
                        ),
                    },
                    {
                        "id": uuid4(),
                        "name": prefix + "_api",
                        "source": "custom",
                        "config": json.dumps(
                            {
                                "custom_api": {
                                    "integration_id": str(uuid4()),
                                    "operation_key": "read",
                                    "method": "GET",
                                    "path": "/record",
                                    "parameters": [],
                                    "has_request_body": False,
                                    "input_schema": {"type": "object", "properties": {}},
                                }
                            }
                        ),
                    },
                ],
            )
            await session.commit()
        statements.clear()
        checkouts.clear()
        mixed = await management.list_global_tool_summaries(
            include_disabled=True,
            current_user=authenticated_principal_fixture(user_id="auth0|lease", tenant_name=os.environ["TENANT"]),
        )
        by_name = {item.name: item for item in mixed}
        mcp = by_name[prefix + "_mcp"]
        assert (mcp.display_name, mcp.group, mcp.tags) == ("MCP Label", "MCP", ["mcp"])
        assert (mcp.mcp_server_id, mcp.mcp_server_name, mcp.requires_approval) == (str(server_id), "Fixture MCP", True)
        api = by_name[prefix + "_api"]
        assert (api.group, api.icon, api.requires_approval) == ("API Integrations", "plug-2", True)
        assert len(mixed) == count + 2
        assert len(statements) == 3 and len(checkouts) == 1
        assert engine.pool.checkedout() == 0
    finally:
        if event.contains(engine, "before_cursor_execute", query):
            event.remove(engine, "before_cursor_execute", query)
        if event.contains(engine, "checkout", checkout):
            event.remove(engine, "checkout", checkout)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM tools WHERE name LIKE :prefix"), {"prefix": prefix + "%"})
            await session.execute(text("DELETE FROM mcp_servers WHERE id=:id"), {"id": server_id})
            await session.commit()
        monkeypatch.undo()
        set_current_tenant(None)
        await db.close()


async def test_failed_mcp_server_name_lookup_does_not_abort_catalog_reads(monkeypatch):
    db = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await db.initialize()
    prefix = "lease_" + uuid4().hex
    tool_id, server_id, agent_id = uuid4(), uuid4(), str(uuid4())
    principal = authenticated_principal_fixture(user_id="auth0|lease", tenant_name=os.environ["TENANT"])

    async def database():
        return db

    async def allowed(*_args, **_kwargs):
        return None

    async def operation():
        return "fixture"

    async def failing_lookup(*, session=None):
        # A statement-level failure on the borrowed session, as a lock or statement timeout would produce.
        await session.execute(text("SELECT display_name FROM mcp_servers_relation_that_does_not_exist"))

    runtime = Tool(name=prefix + "_mcp", description="Fixture", func=operation)
    for module in (management, mcp_service, tool_service):
        monkeypatch.setattr(module, "get_database", database)
    monkeypatch.setattr(management, "_require_agent_control_plane_admin", allowed)
    monkeypatch.setattr(management, "_ensure_tool_catalog_for_settings", allowed)
    monkeypatch.setattr(management.tool_registry, "get_tool", lambda name: runtime if name == runtime.name else None)
    monkeypatch.setattr(management.tool_registry, "list_all_tools", lambda: [runtime])
    monkeypatch.setattr(mcp_service.McpService, "list_server_display_names", failing_lookup)
    set_current_tenant(os.environ["TENANT"])
    engine = db.engine.sync_engine
    checkouts = []

    def checkout(*_args):
        checkouts.append(1)

    try:
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO tools(id,name,description,source,is_active,configuration) "
                    "VALUES (:id,:name,'Fixture','mcp_server',true,CAST(:config AS jsonb))"
                ),
                {
                    "id": tool_id,
                    "name": runtime.name,
                    "config": json.dumps(
                        {
                            "mcp": {
                                "server_id": str(server_id),
                                "remote_tool_name": "fixture",
                                "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                                "tool_digest": "a" * 64,
                                "credential_scope_policy": "tenant_required",
                                "catalog_status": "active",
                            }
                        }
                    ),
                },
            )
            await session.execute(
                text("INSERT INTO agents (id,name,is_system_agent,is_active) VALUES (:id,:name,false,true)"),
                {"id": agent_id, "name": prefix},
            )
            await session.execute(
                text("INSERT INTO agent_tools (agent_id,tool_id,is_active) VALUES (:agent,:tool,true)"),
                {"agent": agent_id, "tool": tool_id},
            )
            await session.commit()
        event.listen(engine, "checkout", checkout)
        listed = await management.list_global_tools(include_disabled=True, current_user=principal)
        summaries = await management.list_global_tool_summaries(include_disabled=True, current_user=principal)
        detail = await management.get_global_tool_detail(tool_id, current_user=principal)
        for item in (
            next(tool for tool in listed if tool.id == str(tool_id)),
            next(tool for tool in summaries if tool.id == str(tool_id)),
            detail,
        ):
            assert (item.mcp_server_id, item.mcp_server_name) == (str(server_id), None)
            assert [(agent.id, agent.name) for agent in item.agents] == [(agent_id, prefix)]
        assert len(checkouts) == 3
        assert engine.pool.checkedout() == 0
    finally:
        if event.contains(engine, "checkout", checkout):
            event.remove(engine, "checkout", checkout)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM tools WHERE id=:id"), {"id": tool_id})
            await session.execute(text("DELETE FROM agents WHERE id=:id"), {"id": agent_id})
            await session.commit()
        monkeypatch.undo()
        set_current_tenant(None)
        await db.close()


@pytest.mark.parametrize("stored", ["null", "{}"])
async def test_summaries_list_a_custom_tool_with_an_empty_stored_configuration_like_the_full_list(monkeypatch, stored):
    """tools.configuration may hold the JSON literal null; the full list reads it as an empty object."""
    db = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await db.initialize()
    name = "nullcfg_" + uuid4().hex
    tool_id = uuid4()
    principal = authenticated_principal_fixture(user_id="auth0|lease", tenant_name=os.environ["TENANT"])

    async def database():
        return db

    async def allowed(*_args, **_kwargs):
        return None

    for module in (management, mcp_service, tool_service):
        monkeypatch.setattr(module, "get_database", database)
    monkeypatch.setattr(management, "_require_agent_control_plane_admin", allowed)
    monkeypatch.setattr(management, "_ensure_tool_catalog_for_settings", allowed)
    monkeypatch.setattr(management.tool_registry, "get_tool", lambda _name: None)
    monkeypatch.setattr(management.tool_registry, "list_all_tools", list)
    set_current_tenant(os.environ["TENANT"])
    try:
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO tools(id,name,description,source,is_active,configuration,function_code) "
                    "VALUES (:id,:name,'Fixture','custom',true,CAST(:stored AS jsonb),:code)"
                ),
                {
                    "id": tool_id,
                    "name": name,
                    "stored": stored,
                    "code": f"async def {name}() -> str:\n    return 'x'\n",
                },
            )
            await session.commit()
        listed = await management.list_global_tools(include_disabled=True, current_user=principal)
        summaries = await management.list_global_tool_summaries(include_disabled=True, current_user=principal)
        full = next(tool for tool in listed if tool.id == str(tool_id))
        summary = next(tool for tool in summaries if tool.id == str(tool_id))
        assert summary.model_dump() == {key: getattr(full, key) for key in management.ToolSummary.model_fields}
        assert [tool.id for tool in summaries] == [tool.id for tool in listed]
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM tools WHERE id=:id"), {"id": tool_id})
            await session.commit()
        monkeypatch.undo()
        set_current_tenant(None)
        await db.close()
