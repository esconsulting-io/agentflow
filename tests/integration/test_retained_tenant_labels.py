"""A mismatched retained label is visible without exposing data or rewriting evidence."""

import asyncio
from contextlib import contextmanager
from uuid import uuid4

import psycopg
import pytest
import sqlalchemy as sa

from framework.database.connection import get_database
from scripts.audit_tenant_labels import audit_tenant_labels

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_label_inventory_reports_wrong_owner_without_mutating_rows(processing_tenant):
    db = await get_database()
    key = uuid4().hex[:20]
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO cached_results (id,conversation_id,data,tenant_id) "
                "VALUES (:id,'audit-local','{}','foreign-secret-tenant')"
            ),
            {"id": key},
        )

    @contextmanager
    def connect(tenant, env):
        assert tenant == processing_tenant
        url = db.engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
        with psycopg.connect(url, options="-c default_transaction_read_only=on") as conn:
            yield conn

    report = await asyncio.to_thread(audit_tenant_labels, [processing_tenant], connector=connect)
    assert not report["ok"]
    assert report["tenants"][0]["state"] == "mismatch"
    (cache,) = [row for row in report["tenants"][0]["tables"] if row["table"] == "cached_results"]
    assert cache["mismatched"] == 1
    assert "foreign-secret-tenant" not in str(report)
    async with db.async_session_factory() as session, session.begin():
        assert (
            await session.scalar(sa.text("SELECT tenant_id FROM cached_results WHERE id=:id"), {"id": key})
            == "foreign-secret-tenant"
        )
        await session.execute(sa.text("DELETE FROM cached_results WHERE id=:id"), {"id": key})
    assert not audit_tenant_labels([], connector=connect)["ok"]
