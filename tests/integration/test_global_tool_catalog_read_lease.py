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
        assert len(statements) == 2 and len(checkouts) == 1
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
        assert engine.pool.checkedout() == 0
    finally:
        if event.contains(engine, "before_cursor_execute", query):
            event.remove(engine, "before_cursor_execute", query)
        if event.contains(engine, "checkout", checkout):
            event.remove(engine, "checkout", checkout)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM tools WHERE name LIKE :prefix"), {"prefix": prefix + "%"})
            await session.commit()
        monkeypatch.undo()
        set_current_tenant(None)
        await db.close()
