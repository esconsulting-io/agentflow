from __future__ import annotations

import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import event

from app.endpoints import mcp as mcp_endpoint
from framework.database.connection import get_database, set_current_tenant
from framework.mcp.service import McpService
from framework.services.tool_service import ToolService
from framework.utils.encryption import get_encryption_service
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TENANT = os.getenv("TENANT", "syncly")


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


async def test_mcp_server_batch_lookups_use_constant_queries_and_preserve_persistence_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    suffix = uuid.uuid4().hex[:12]
    principal = authenticated_principal_fixture(
        user_id=f"svc|batch-caller-{suffix}",
        email="batch-caller@example.com",
        tenant_name=TENANT,
        principal_type="machine",
        token_scopes=["agentflow:admin", "tools:write"],
        raw_token=None,
    )
    caller_user_id = principal.user_id
    other_user_id = authenticated_principal_fixture(
        user_id=f"svc|batch-other-{suffix}",
        email="batch-other@example.com",
        tenant_name=TENANT,
        principal_type="machine",
        token_scopes=[],
        raw_token=None,
    ).user_id
    servers = []

    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            for index in range(4):
                auth_type = "static_headers" if index == 0 else "oauth"
                credential_scope = "tenant" if index == 0 else "user"
                server = await McpService.create_server(
                    name=f"batch_{suffix}_{index}",
                    display_name=f"Batch {suffix} {index}",
                    endpoint_url=f"https://batch-{suffix}-{index}.example.com/mcp",
                    auth_type=auth_type,
                    allowed_credential_scopes=(credential_scope,),
                    default_credential_scope=credential_scope,
                    session=session,
                )
                servers.append(server)

            await McpService.upsert_credential(
                server_id=servers[0].id,
                credential_scope="tenant",
                user_id=None,
                auth_type="static_headers",
                payload={"headers": {"Authorization": "Bearer tenant-token"}},
                background_safe=True,
                session=session,
            )
            await McpService.upsert_credential(
                server_id=servers[1].id,
                credential_scope="user",
                user_id=caller_user_id,
                auth_type="oauth",
                payload={"tokens": {"access_token": "caller-token-1", "token_type": "Bearer"}},
                session=session,
            )
            await McpService.upsert_credential(
                server_id=servers[1].id,
                credential_scope="user",
                user_id=other_user_id,
                auth_type="oauth",
                payload={"tokens": {"access_token": "other-token-1", "token_type": "Bearer"}},
                session=session,
            )
            await McpService.upsert_credential(
                server_id=servers[2].id,
                credential_scope="user",
                user_id=caller_user_id,
                auth_type="oauth",
                payload={"tokens": {"access_token": "caller-token-2", "token_type": "Bearer"}},
                session=session,
            )
            await McpService.upsert_credential(
                server_id=servers[3].id,
                credential_scope="user",
                user_id=other_user_id,
                auth_type="oauth",
                payload={"tokens": {"access_token": "other-token-3", "token_type": "Bearer"}},
                session=session,
            )

            created_tools = []
            for server_index, tool_count in ((0, 2), (1, 2), (3, 1)):
                for tool_index in range(tool_count):
                    created_tools.append(
                        await ToolService.create_mcp_tool(
                            user_id=caller_user_id,
                            name=f"mcp_batch_{suffix}_{server_index}_{tool_index}",
                            display_name=f"Batch tool {server_index}-{tool_index}",
                            description="Batch MCP lookup integration fixture",
                            mcp_config={
                                "server_id": servers[server_index].id,
                                "remote_tool_name": f"tool_{tool_index}",
                                "input_schema": {
                                    "type": "object",
                                    "properties": {},
                                    "additionalProperties": False,
                                },
                                "output_schema": None,
                                "tool_digest": "a" * 64,
                                "credential_scope_policy": "tenant_required",
                                "catalog_status": "active",
                            },
                            session=session,
                        )
                    )

            deleted_tool = created_tools[3]
            await session.execute(
                sa.text("""
                    UPDATE tools
                    SET extra_metadata = COALESCE(extra_metadata, '{}'::jsonb)
                        || CAST(:deleted_metadata AS jsonb)
                    WHERE id = :tool_id
                """),
                {
                    "tool_id": deleted_tool.id,
                    "deleted_metadata": '{"inactive_reason":"deleted"}',
                },
            )
            await session.commit()

        assert db.engine is not None
        created_server_ids = {server.id for server in servers}
        expected_created_server_order = [
            server.id for server in await McpService.list_servers() if server.id in created_server_ids
        ]
        list_queries: list[str] = []

        def _record_lookup_query(_conn, _cursor, statement, _parameters, _context, _executemany):  # noqa: ANN001
            if any(table in statement for table in ("FROM mcp_servers", "FROM tools", "FROM mcp_credentials")):
                list_queries.append(statement)

        event.listen(db.engine.sync_engine, "before_cursor_execute", _record_lookup_query)
        try:
            responses = await mcp_endpoint.list_mcp_servers(principal)
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", _record_lookup_query)

        assert len(list_queries) == 3
        assert sum("FROM mcp_servers" in query for query in list_queries) == 1
        assert sum("FROM tools" in query for query in list_queries) == 1
        assert sum("FROM mcp_credentials" in query for query in list_queries) == 1
        response_by_id = {response.id: response for response in responses}
        assert [
            response.id for response in responses if response.id in created_server_ids
        ] == expected_created_server_order
        assert {server.id: response_by_id[server.id].imported_tool_count for server in servers} == {
            servers[0].id: 2,
            servers[1].id: 1,
            servers[2].id: 0,
            servers[3].id: 1,
        }
        assert [summary.credential_scope for summary in response_by_id[servers[0].id].credentials] == ["tenant"]
        assert [summary.user_id for summary in response_by_id[servers[0].id].credentials] == [None]
        assert [summary.credential_scope for summary in response_by_id[servers[1].id].credentials] == ["user"]
        assert [summary.user_id for summary in response_by_id[servers[1].id].credentials] == [caller_user_id]
        assert [summary.credential_scope for summary in response_by_id[servers[2].id].credentials] == ["user"]
        assert response_by_id[servers[3].id].credentials == []
        assert all(
            not hasattr(summary, "encrypted_payload")
            for server in servers
            for summary in response_by_id[server.id].credentials
        )
    finally:
        for server in servers:
            await McpService.delete_server(server.id)
        get_encryption_service.cache_clear()
