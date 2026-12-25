"""The check after each test reports a committed schema change and nothing else.

Defect caught: two migration tests left an older schema in the shared session database, so later tests on the same
worker passed or failed by order (#3688, #3691). A check that stopped reporting would hide the next one.
"""

import uuid

import psycopg
import pytest

from agentflow_core.database.tenant_provisioning import TenantProvisioner
from tests.fixtures.session_database import clone_migrated_tenant
from tests.fixtures.session_schema import SessionSchema

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_only_a_committed_schema_change_is_reported_and_only_once(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
) -> None:
    provisioner = TenantProvisioner()
    tenant = f"schema-check-{uuid.uuid4().hex[:12]}"
    await clone_migrated_tenant(tenant)
    try:
        url = provisioner._get_tenant_connection_string(tenant).replace("postgresql+asyncpg://", "postgresql://")
        schema = SessionSchema(url)
        with psycopg.connect(url) as connection:
            connection.execute("ALTER TABLE conversations ADD COLUMN rolled_back integer")
            connection.rollback()
            connection.execute("CREATE TEMPORARY TABLE scratch (id integer)")
            connection.execute("TRUNCATE conversations CASCADE")
            connection.commit()
            assert schema.changes() == []

            connection.execute("ALTER TABLE conversations ADD COLUMN committed integer")
            connection.commit()
            assert [change.split()[:3] for change in schema.changes()] == [["+", "column", "conversations.committed"]]

            connection.execute("ALTER TABLE conversations ENABLE ROW LEVEL SECURITY")
            connection.commit()
        assert [change.split()[:3] for change in schema.changes()] == [
            ["-", "relation", "conversations"],
            ["+", "relation", "conversations"],
        ]
        assert schema.changes() == []
        schema.close()
    finally:
        await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
