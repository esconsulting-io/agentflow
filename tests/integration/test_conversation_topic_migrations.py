"""Exercise the actual topic upgrade while another connection writes conversations."""

import asyncio
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
import psycopg
import pytest
from sqlalchemy import Engine, event

from framework.database.tenant_provisioning import TenantProvisioner

pytestmark = [pytest.mark.integration, pytest.mark.database]
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("invalid_index", [False, True])
async def test_topic_upgrade_keeps_writes_available_and_can_resume(invalid_index):
    tenant = f"topic-migration-test-{uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    assert await provisioner.create_database(tenant)
    url = provisioner._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False)
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.attributes["database_url"] = url
    checked = []

    def check_writer(_conn, _cursor, statement, _parameters, _context, _executemany):
        if "CREATE INDEX" not in statement or "conversation_topic_eligible_idx" not in statement:
            return
        with psycopg.connect(url) as writer:
            writer.execute("SET LOCAL lock_timeout = '250ms'")
            writer.execute("UPDATE conversations SET title='write succeeded' WHERE id='migration-probe'")
        checked.append(True)
        # Simulate loss of the migration process after the expensive step. The
        # committed 0245 schema must remain a usable restart boundary.
        raise RuntimeError("interrupted after index build")

    try:
        await asyncio.to_thread(command.upgrade, config, "0244_maintenance_claim_scope_partition")
        with psycopg.connect(url) as seed:
            seed.execute("INSERT INTO conversations(id) VALUES ('migration-probe')")
        event.listen(Engine, "after_cursor_execute", check_writer)
        try:
            with pytest.raises(RuntimeError, match="interrupted after index build"):
                await asyncio.to_thread(command.upgrade, config, "head")
        finally:
            event.remove(Engine, "after_cursor_execute", check_writer)
        assert checked == [True]
        with psycopg.connect(url) as connection:
            assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
                "0245_conversation_topics",
            )
            assert connection.execute("SELECT title FROM conversations WHERE id='migration-probe'").fetchone() == (
                "write succeeded",
            )
        if invalid_index:
            # A cancelled/failed concurrent build can leave a named but invalid
            # index. An IF NOT EXISTS alone would silently retain that residue.
            with psycopg.connect(url, autocommit=True) as connection:
                connection.execute("DROP INDEX conversation_topic_eligible_idx")
                connection.execute("INSERT INTO conversations(id) VALUES ('migration-probe-duplicate')")
                with pytest.raises(psycopg.errors.UniqueViolation):
                    connection.execute(
                        "CREATE UNIQUE INDEX CONCURRENTLY conversation_topic_eligible_idx ON conversations(is_active)"
                    )
                assert connection.execute(
                    "SELECT indisvalid FROM pg_index WHERE indexrelid='conversation_topic_eligible_idx'::regclass"
                ).fetchone() == (False,)
        await asyncio.to_thread(command.upgrade, config, "head")
        with psycopg.connect(url) as connection:
            assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
                ScriptDirectory.from_config(config).get_current_head(),
            )
            assert connection.execute("SELECT color FROM conversation_topics WHERE id='other'").fetchone() == (
                "#616161",
            )
            assert connection.execute(
                "SELECT indisvalid FROM pg_index WHERE indexrelid='conversation_topic_eligible_idx'::regclass"
            ).fetchone() == (True,)
        await asyncio.to_thread(command.downgrade, config, "0245_conversation_topics")
        with psycopg.connect(url) as connection:
            assert connection.execute("SELECT to_regclass('conversation_topic_eligible_idx')").fetchone() == (None,)
        await asyncio.to_thread(command.upgrade, config, "head")
        with psycopg.connect(url) as connection:
            assert connection.execute("SELECT color FROM conversation_topics WHERE id='other'").fetchone() == (
                "#616161",
            )
    finally:
        result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
        assert result.database_dropped


async def test_topic_downgrade_drops_unused_schema_but_keeps_paid_work_evidence():
    tenant = f"topic-migration-test-{uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    assert await provisioner.create_database(tenant)
    url = provisioner._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False)
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.attributes["database_url"] = url
    try:
        await asyncio.to_thread(command.upgrade, config, "head")
        # Nothing classified yet: later migrations' rollback tests must be able to pass through.
        await asyncio.to_thread(command.downgrade, config, "0244_maintenance_claim_scope_partition")
        with psycopg.connect(url) as connection:
            assert connection.execute("SELECT to_regclass('conversation_topic_progress')").fetchone() == (None,)
            assert (
                connection.execute(
                    "SELECT column_default FROM information_schema.columns "
                    "WHERE table_name='tenant_config' AND column_name='llm_helper_models'"
                )
                .fetchone()[0]
                .find("conversation_topics")
                == -1
            )
        await asyncio.to_thread(command.upgrade, config, "head")
        with psycopg.connect(url) as connection:
            connection.execute("INSERT INTO conversations(id) VALUES ('topic-evidence')")
            connection.execute(
                "INSERT INTO conversation_topic_progress(conversation_id, status, claim_token) "
                "VALUES ('topic-evidence', 'dispatching', gen_random_uuid())"
            )
        with pytest.raises(RuntimeError, match="paid-work completion evidence"):
            await asyncio.to_thread(command.downgrade, config, "0244_maintenance_claim_scope_partition")
        with psycopg.connect(url) as connection:
            assert connection.execute("SELECT count(*) FROM conversation_topic_progress").fetchone() == (1,)
    finally:
        result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
        assert result.database_dropped
