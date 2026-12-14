"""Installation exclusions and the core restoration preserve unrelated assignments."""

import importlib
import os
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.artifacts.defaults import artifact_id_for
from framework.database._agent_catalog_mixin import _AgentCatalogMixin
from framework.services.agent_catalog_store import AgentCatalogStore
from framework.skills.defaults import skill_id_for

AUTHORING_SKILL_NAMES = ("artifact-authoring", "skill-authoring", "tool-authoring")
AUTHORING_ARTIFACT_TYPES = ("draft_artifact_renderer", "draft_skill", "draft_tool")

pytestmark = [
    pytest.mark.integration,
]


async def test_exclusions_and_restoration_are_targeted_and_idempotent(monkeypatch):
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.connect() as connection:
            await connection.execute(
                text("CREATE TEMP TABLE agents (id text PRIMARY KEY, name text, is_system_agent boolean)")
            )
            # The link tables as of the archived_at expand: this release writes archived_at, the 0268 restore (an
            # older writer) writes is_active, and the expand's sync trigger keeps the two in step.
            await connection.execute(
                text("""
                    CREATE FUNCTION pg_temp.link_sync_archived_at() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN
                        IF TG_OP = 'INSERT' THEN
                            IF NEW.archived_at IS NULL AND NOT NEW.is_active THEN
                                NEW.archived_at := now();
                            END IF;
                        ELSIF NEW.archived_at IS NOT DISTINCT FROM OLD.archived_at
                              AND NEW.is_active IS DISTINCT FROM OLD.is_active THEN
                            NEW.archived_at := CASE WHEN NEW.is_active THEN NULL ELSE now() END;
                        END IF;
                        NEW.is_active := NEW.archived_at IS NULL;
                        RETURN NEW;
                    END;
                    $$
                """)
            )
            for table, column in (("agent_skills", "skill_id"), ("agent_artifacts", "artifact_id")):
                await connection.execute(
                    text(
                        f"CREATE TEMP TABLE {table} (agent_id text, {column} uuid, is_active boolean DEFAULT true, "
                        "archived_at timestamptz, assignment_source text DEFAULT 'user', "
                        "PRIMARY KEY (agent_id, " + column + "))"
                    )
                )
                await connection.execute(
                    text(
                        f"CREATE TRIGGER {table}_sync BEFORE INSERT OR UPDATE ON {table} "
                        "FOR EACH ROW EXECUTE FUNCTION pg_temp.link_sync_archived_at()"
                    )
                )
            await connection.execute(
                text(
                    "INSERT INTO agents VALUES ('main', 'MainAgent', true), "
                    "('other', 'OtherAgent', true), ('custom', 'MainAgent', false)"
                )
            )
            for table, column, ids in (
                ("agent_skills", "skill_id", [skill_id_for(name) for name in AUTHORING_SKILL_NAMES]),
                ("agent_artifacts", "artifact_id", [artifact_id_for(name) for name in AUTHORING_ARTIFACT_TYPES]),
            ):
                await connection.execute(
                    text(f"INSERT INTO {table} (agent_id, {column}) VALUES (:agent_id, CAST(:resource_id AS uuid))"),
                    [
                        {"agent_id": agent_id, "resource_id": resource_id}
                        for agent_id in ("main", "other", "custom")
                        for resource_id in ids
                    ],
                )
                await connection.execute(
                    text(f"INSERT INTO {table} (agent_id, {column}) VALUES ('main', CAST(:id AS uuid))"),
                    {"id": str(uuid.uuid4())},
                )
                await connection.execute(
                    text(
                        f"INSERT INTO {table} (agent_id, {column}, is_active) VALUES ('main', CAST(:id AS uuid), false)"
                    ),
                    {"id": str(uuid.uuid4())},
                )
                await connection.execute(
                    text(f"UPDATE {table} SET is_active = false WHERE agent_id = 'custom' AND {column} = :id"),
                    {"id": uuid.UUID(ids[0])},
                )
            await connection.commit()
            catalog = _AgentCatalogMixin()
            catalog.async_session_factory = async_sessionmaker(connection, expire_on_commit=False)
            for _ in range(2):
                await AgentCatalogStore(catalog).apply_resource_assignment_exclusions(
                    skill_assignments=[("MainAgent", skill_id_for(name)) for name in AUTHORING_SKILL_NAMES],
                    artifact_assignments=[("MainAgent", artifact_id_for(name)) for name in AUTHORING_ARTIFACT_TYPES],
                )
                for table in ("agent_skills", "agent_artifacts"):
                    counts = dict(
                        (
                            await connection.execute(
                                text(f"SELECT agent_id, COUNT(*) FROM {table} WHERE is_active GROUP BY agent_id")
                            )
                        ).all()
                    )
                    assert counts == {"main": 1, "other": 3, "custom": 2}
                    assert (await connection.execute(text(f"SELECT COUNT(*) FROM {table}"))).scalar_one() == 11
            migration = importlib.import_module("migrations.versions.0268_restore_main_authoring")
            for _ in range(2):

                def restore(sync_connection):
                    monkeypatch.setattr(migration, "op", SimpleNamespace(get_bind=lambda: sync_connection))
                    migration.upgrade()

                await connection.run_sync(restore)
                for table in ("agent_skills", "agent_artifacts"):
                    active = dict(
                        (
                            await connection.execute(
                                text(f"SELECT agent_id, COUNT(*) FROM {table} WHERE is_active GROUP BY agent_id")
                            )
                        ).all()
                    )
                    assert active == {"main": 4, "other": 3, "custom": 2}
    finally:
        await engine.dispose()
