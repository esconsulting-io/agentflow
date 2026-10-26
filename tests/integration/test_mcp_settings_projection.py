"""MCP summaries preserve visibility/counts without fetching schemas or encrypted secrets."""

import json

import pytest
from sqlalchemy import event, text

from app.endpoints import mcp
from framework.mcp.service import McpService
from tests.integration.test_settings_catalog_read_leases import catalog_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]


@pytest.mark.parametrize("count", [1, 50])
async def test_mcp_settings_metadata_excludes_catalog_and_secret_payloads(monkeypatch, count):
    async with catalog_fixture(monkeypatch, count) as (db, ids, body, principal, suffix):
        catalog = {"tools": [{"name": f"tool_{i}", "description": "schema " * 1024} for i in range(32)]}
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM mcp_credentials WHERE server_id=ANY(:ids)"), {"ids": ids})
            await session.execute(
                text(
                    "UPDATE mcp_servers SET last_catalog=CAST(:catalog AS jsonb), "
                    "oauth_client_secret_encrypted=:secret, auth_type='oauth', "
                    "allowed_credential_scopes=ARRAY['user'], default_credential_scope='user', "
                    "oauth_issuer='https://fixture.example/oauth', oauth_client_id='fixture-client' "
                    "WHERE id=ANY(:ids)"
                ),
                {"catalog": json.dumps(catalog), "secret": "encrypted fixture secret", "ids": ids},
            )
            await session.commit()
        with monkeypatch.context() as legacy:
            legacy.setattr(McpService, "list_server_summaries", McpService.list_servers)
            baseline = await mcp.list_mcp_servers(current_user=principal)
        with monkeypatch.context() as legacy:

            async def legacy_connections(**kwargs):
                return await McpService.list_servers(session=kwargs.get("session"))

            legacy.setattr(McpService, "list_server_summaries", legacy_connections)
            baseline_connections = await mcp.list_mcp_connections(current_user=principal)
        columns = []
        leases = []

        def query(conn, cursor, statement, parameters, context, executemany):
            if "FROM mcp_servers" in statement:
                columns.append({field[0] for field in cursor.description})

        def checkout(*args):
            leases.append(1)

        event.listen(db.engine.sync_engine, "after_cursor_execute", query)
        event.listen(db.engine.sync_engine, "checkout", checkout)
        try:
            actual = await mcp.list_mcp_servers(current_user=principal)
            assert [r.model_dump() for r in actual] == [r.model_dump() for r in baseline]
            assert len(leases) == 1 and len(columns) == 1
            assert "last_catalog" not in columns[0]
            assert "oauth_client_secret_encrypted" not in columns[0]
            own = [r for r in actual if r.id in ids]
            assert len(own) == count
            assert all(r.catalog_tool_count == 32 and r.has_oauth_client_secret for r in own)
            leases.clear()
            columns.clear()
            detail = await mcp.get_mcp_server(ids[0], current_user=principal)
            assert detail.model_dump() == next(r.model_dump() for r in actual if r.id == ids[0])
            assert "last_catalog" not in columns[0] and "oauth_client_secret_encrypted" not in columns[0]
            assert len(leases) == 1
            leases.clear()
            columns.clear()
            connections = await mcp.list_mcp_connections(current_user=principal)
            assert [r.model_dump() for r in connections] == [r.model_dump() for r in baseline_connections]
            assert "catalog_tool_count" not in columns[0] and "last_catalog" not in columns[0]
            assert len(leases) == 1
            leases.clear()
            columns.clear()
            names = await McpService.list_server_display_names()
            assert {i: names[i] for i in ids} == dict.fromkeys(ids, "Fixture")
            assert columns == [{"id", "display_name"}] and len(leases) == 1
            assert db.engine.sync_engine.pool.checkedout() == 0
        finally:
            event.remove(db.engine.sync_engine, "after_cursor_execute", query)
            event.remove(db.engine.sync_engine, "checkout", checkout)
        assert all(s.last_catalog == catalog for s in await McpService.list_servers() if s.id in ids)


@pytest.mark.parametrize("catalog", [None, {}, {"tools": {}}, {"tools": []}, []])
async def test_mcp_summary_preserves_zero_count_for_non_array_catalogs(monkeypatch, catalog):
    async with catalog_fixture(monkeypatch, 1) as (db, ids, body, principal, suffix):
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE mcp_servers SET last_catalog=CAST(:catalog AS jsonb) WHERE id=:id"),
                {"id": ids[0], "catalog": json.dumps(catalog)},
            )
            await session.commit()
        own = next(s for s in await McpService.list_server_summaries() if s.id == ids[0])
        assert own.catalog_tool_count == 0
        assert own.has_oauth_client_secret is False


async def test_mcp_server_detail_keeps_stored_status_for_expired_oauth_credential(monkeypatch):
    async with catalog_fixture(monkeypatch, 1) as (db, ids, body, principal, suffix):
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE mcp_credentials SET auth_type='oauth', status='active', refreshable=false, "
                    "encrypted_payload=CAST('{\"fixture\": true}' AS jsonb), "
                    "token_expires_at=now() AT TIME ZONE 'utc' - interval '1 hour' WHERE server_id=:id"
                ),
                {"id": ids[0]},
            )
            await session.commit()
        legacy = await mcp._server_response_with_lookups(await McpService.get_server(ids[0]), principal)
        leases = []

        def checkout(*args):
            leases.append(1)

        event.listen(db.engine.sync_engine, "checkout", checkout)
        try:
            detail = await mcp.get_mcp_server(ids[0], current_user=principal)
        finally:
            event.remove(db.engine.sync_engine, "checkout", checkout)
        assert [c.status for c in detail.credentials] == ["active"]
        assert detail.model_dump() == legacy.model_dump()
        assert len(leases) == 1
        listed = next(r for r in await mcp.list_mcp_servers(current_user=principal) if r.id == ids[0])
        assert [c.status for c in listed.credentials] == ["needs_reauth"]
