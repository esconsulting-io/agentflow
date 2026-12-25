"""Notified catalogs load one exact tenant-credential page, independent of page size."""

import pytest
from sqlalchemy import event, text

from agentflow_core.mcp.service import McpService
from tests.integration.test_settings_catalog_read_leases import catalog_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("count", [1, 20])
async def test_worker_credential_page_is_one_read_and_preserves_disabled_status(monkeypatch, count):
    async with catalog_fixture(monkeypatch, count + 1) as (db, ids, _body, _principal, _suffix):
        selected = ids[:count]
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE mcp_credentials SET status='disabled' WHERE server_id=:id"), {"id": selected[0]}
            )
            await session.execute(
                text("""
                INSERT INTO mcp_credentials(id,server_id,credential_scope,user_id,auth_type)
                VALUES(gen_random_uuid(),:id,'user','foreign-member','none')
            """),
                {"id": selected[0]},
            )
        queries = []

        def observe(_conn, _cursor, sql, _params, _context, _many):
            queries.append(sql)

        event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
        try:
            credentials = await McpService.list_tenant_runtime_credentials(selected)
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", observe)
        assert len(queries) == 1
        assert set(credentials) == set(selected)
        assert all(row.credential_scope == "tenant" and row.user_id is None for row in credentials.values())
        assert credentials[selected[0]].status == "disabled"
