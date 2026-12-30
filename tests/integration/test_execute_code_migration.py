"""Upgrade actual catalog rows and verify explicit removal, approval and skill requirements."""

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text

from agentflow_core._migration_imports import migration_imports
from agentflow_core.artifacts.defaults import artifact_id_for
from agentflow_core.database.connection import get_database

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_execution_assignments_survive_upgrade(processing_tenant, monkeypatch):
    db = await get_database()
    async with db.async_session_factory() as session:
        connection = await session.connection()

        @migration_imports()
        def upgrade(conn):
            migration = importlib.import_module("agentflow_core.migrations.versions.0521_execute_code")
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(conn)))
            migration.upgrade()

        # Temporary copies use the installed schema and keep the session catalog untouched.
        for table in ("tools", "artifacts", "agent_tools", "agent_artifacts", "skills"):
            await session.execute(text(f"CREATE TEMP TABLE {table} (LIKE public.{table} INCLUDING ALL) ON COMMIT DROP"))
        ids = {"tool": uuid4(), "artifact": artifact_id_for("python_execution_result")}
        await session.execute(
            text("INSERT INTO tools(id, name, source, available) VALUES (:tool, 'python_analysis', 'system', false)"),
            ids,
        )
        await session.execute(
            text("""
            INSERT INTO agent_tools(agent_id, tool_id, config, archived_at)
            VALUES ('added', :tool, '{"require_approval": true}', null), ('removed', :tool, '{}', now())
        """),
            ids,
        )
        await session.execute(
            text("""
            INSERT INTO artifacts(id, name, description, label)
            VALUES (:artifact, 'python_execution_result', 'Output', 'Python')
        """),
            ids,
        )
        await session.execute(
            text("INSERT INTO agent_artifacts(agent_id, artifact_id) VALUES ('added', :artifact)"), ids
        )
        await session.execute(
            text("""
            INSERT INTO skills(id, name, description, body, required_tools, required_artifacts)
            VALUES (gen_random_uuid(), 'analysis', 'Run', 'original',
                '["python_analysis"]','["python_execution_result"]')
        """)
        )
        await connection.run_sync(upgrade)
        await connection.run_sync(upgrade)
        rows = await session.execute(
            text("""
            SELECT agent_id, config, a.archived_at IS NOT NULL FROM agent_tools a JOIN tools t ON t.id=a.tool_id
            WHERE t.name='execute_code' AND NOT t.available ORDER BY agent_id
        """)
        )
        assert rows.all() == [("added", {"require_approval": True}, False), ("removed", {}, True)]
        assert str(await session.scalar(text("SELECT artifact_id FROM agent_artifacts"))) == artifact_id_for(
            "code_execution_result"
        )
        assert (
            await session.execute(text("SELECT required_tools, required_artifacts, body, revision FROM skills"))
        ).one() == (["execute_code"], ["code_execution_result"], "original", 2)
