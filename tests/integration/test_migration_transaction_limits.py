"""Migration retries must retain committed prior revisions and release blocked DDL promptly."""

import asyncio
import os
from pathlib import Path
import sys
from uuid import uuid4

from alembic.config import Config
from alembic.script import ScriptDirectory
import pytest
import sqlalchemy as sa

from agentflow_core._migration_imports import migration_imports
from agentflow_core.database.connection import get_async_session, get_database

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]
PROJECT_ROOT = Path(__file__).resolve().parents[2]


async def test_migration_contention_preserves_prior_revision_and_resumes_with_explicit_statement_override(
    processing_tenant, tmp_path
):
    db = await get_database()
    with migration_imports():
        base = ScriptDirectory.from_config(Config(str(PROJECT_ROOT / "alembic.ini"))).get_current_head()
    first, last = "data26a_" + uuid4().hex[:12], "data26b_" + uuid4().hex[:12]
    (tmp_path / "first.py").write_text(f"""
from alembic import op
revision = {first!r}
down_revision = {base!r}
branch_labels = depends_on = None
def upgrade():
    op.execute("CREATE TABLE data26_committed (id integer PRIMARY KEY, naive_stamp timestamp, aware_stamp timestamptz)")
    op.execute("INSERT INTO data26_committed VALUES (1,now(),now())")
""")
    (tmp_path / "last.py").write_text(f"""
from alembic import op
revision = {last!r}
down_revision = {first!r}
branch_labels = depends_on = None
def upgrade():
    op.execute("ALTER TABLE data26_populated ADD COLUMN migrated boolean NOT NULL DEFAULT true")
    op.execute("SELECT pg_sleep(2)")
    op.execute("INSERT INTO data26_committed VALUES (2)")
""")
    version_locations = os.pathsep.join((str(PROJECT_ROOT / "agentflow_core/migrations/versions"), str(tmp_path)))
    script = """
import sys
from alembic import command
from alembic.config import Config
config = Config("alembic.ini")
config.set_main_option("path_separator", "os")
config.set_main_option("version_locations", sys.argv[1])
command.upgrade(config, sys.argv[2])
"""

    async def migrate(statement_seconds):
        environment = {
            **os.environ,
            "DATABASE_URL": db.config.connection_string,
            "AGENTFLOW_MIGRATION_LOCK_TIMEOUT_SECONDS": "1",
            "AGENTFLOW_MIGRATION_STATEMENT_TIMEOUT_SECONDS": str(statement_seconds),
        }
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            script,
            version_locations,
            last,
            cwd=PROJECT_ROOT,
            env=environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(process.communicate(), timeout=45)
        return process.returncode, stderr.decode()

    assert processing_tenant.startswith("owned-test-")
    assert db.engine is not None
    quoted = db.engine.dialect.identifier_preparer.quote(processing_tenant)
    async with get_async_session() as session:
        await session.execute(sa.text(f"ALTER DATABASE {quoted} SET timezone TO 'America/New_York'"))
        await session.execute(sa.text("CREATE TABLE data26_populated(id integer PRIMARY KEY, value text NOT NULL)"))
        await session.execute(sa.text("INSERT INTO data26_populated VALUES(1,'preserved')"))
        await session.commit()
    async with get_async_session() as blocker:
        await blocker.execute(sa.text("SELECT * FROM data26_populated FOR UPDATE"))
        code, error = await migrate(10)
        assert code == 1
        assert "lock timeout" in error
        await blocker.rollback()
    async with get_async_session() as session:
        assert await session.scalar(sa.text("SELECT version_num FROM alembic_version")) == first
        assert (await session.execute(sa.text("SELECT id FROM data26_committed"))).scalars().all() == [1]
        assert await session.scalar(sa.text("SELECT value FROM data26_populated")) == "preserved"
        assert (
            await session.scalar(
                sa.text("SELECT naive_stamp = (aware_stamp AT TIME ZONE 'UTC') FROM data26_committed WHERE id=1")
            )
            is True
        )
    code, error = await migrate(1)
    assert code == 1
    assert "statement timeout" in error
    async with get_async_session() as session:
        assert await session.scalar(sa.text("SELECT version_num FROM alembic_version")) == first
        # The failed revision's earlier DDL rolls back with its version update.
        assert (
            await session.scalar(
                sa.text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name='data26_populated' AND column_name='migrated'"
                )
            )
            == 0
        )
    code, error = await migrate(3)
    assert code == 0, error
    async with get_async_session() as session:
        assert await session.scalar(sa.text("SELECT version_num FROM alembic_version")) == last
        assert (await session.execute(sa.text("SELECT id FROM data26_committed ORDER BY id"))).scalars().all() == [1, 2]
        assert (await session.execute(sa.text("SELECT value,migrated FROM data26_populated"))).one() == (
            "preserved",
            True,
        )
