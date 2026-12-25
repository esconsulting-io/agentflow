"""A mismatched retained label is visible without exposing data or rewriting evidence."""

import asyncio
from contextlib import contextmanager
from uuid import uuid4

import psycopg
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import get_database
from agentflow_core.scripts.audit_tenant_labels import audit_tenant_labels

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_label_inventory_reports_wrong_owner_without_mutating_rows(processing_tenant):
    db = await get_database()
    # Core tables no longer carry a tenant label (CQ-036), so a probe table stands in for one restored elsewhere.
    table = f"label_probe_{uuid4().hex[:12]}"
    async with db.async_session_factory() as session, session.begin():
        await session.execute(sa.text(f"CREATE TABLE {table} (id int PRIMARY KEY, tenant_id text)"))
        await session.execute(sa.text(f"INSERT INTO {table} VALUES (1, 'foreign-secret-tenant')"))

    @contextmanager
    def connect(tenant, env):
        assert tenant == processing_tenant
        url = db.engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
        with psycopg.connect(url, options="-c default_transaction_read_only=on") as conn:
            yield conn

    report = await asyncio.to_thread(audit_tenant_labels, [processing_tenant], connector=connect)
    assert not report["ok"]
    assert report["tenants"][0]["state"] == "mismatch"
    (jobs,) = [row for row in report["tenants"][0]["tables"] if row["table"] == table]
    assert jobs["mismatched"] == 1
    assert "foreign-secret-tenant" not in str(report)
    async with db.async_session_factory() as session, session.begin():
        probe = sa.text(f"SELECT tenant_id FROM {table} WHERE id = 1")  # noqa: S608  # QRY-5[literal-fragment]: generated probe table name
        assert await session.scalar(probe) == "foreign-secret-tenant"
        await session.execute(sa.text(f"DROP TABLE {table}"))
    assert not audit_tenant_labels([], connector=connect)["ok"]
