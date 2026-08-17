"""PostgreSQL proof that the artifact-authoring rename preserves assignments."""

from __future__ import annotations

import importlib
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


def test_upgrade_preserves_files_and_agent_assignments(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0175_rename_artifact_authoring_skill"))
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "CREATE TEMP TABLE skills (id uuid PRIMARY KEY, name text UNIQUE NOT NULL, description text NOT NULL, "
                "body text NOT NULL, tags jsonb NOT NULL, required_tools jsonb NOT NULL, created_by_user_id text, "
                "created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(), "
                "revision integer NOT NULL, enabled boolean NOT NULL, is_system_skill boolean NOT NULL, "
                "is_active boolean NOT NULL) ON COMMIT PRESERVE ROWS"
            )
        )
        connection.execute(
            sa.text(
                "CREATE TEMP TABLE skill_files (skill_id uuid NOT NULL, path text NOT NULL, content text NOT NULL, "
                "created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(), "
                "PRIMARY KEY (skill_id, path))"
            )
        )
        connection.execute(
            sa.text(
                "CREATE TEMP TABLE agent_skills (agent_id text NOT NULL, skill_id uuid NOT NULL, "
                "is_active boolean NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), "
                "updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (agent_id, skill_id))"
            )
        )
        connection.execute(
            sa.text(
                "INSERT INTO skills (id, name, description, body, tags, required_tools, revision, enabled, "
                "is_system_skill, is_active) VALUES (CAST(:old_id AS uuid), :old_name, 'desc', 'body', "
                "'[]'::jsonb, '[]'::jsonb, 1, true, true, true)"
            ),
            {"old_id": migration._OLD_ID, "old_name": migration._OLD_NAME},
        )
        connection.execute(
            sa.text(
                "INSERT INTO skill_files (skill_id, path, content) VALUES "
                "(CAST(:old_id AS uuid), 'references/render-spec.md', 'spec')"
            ),
            {"old_id": migration._OLD_ID},
        )
        connection.execute(
            sa.text(
                "INSERT INTO agent_skills (agent_id, skill_id, is_active) VALUES "
                "('agent-1', CAST(:old_id AS uuid), true)"
            ),
            {"old_id": migration._OLD_ID},
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()

        assert (
            connection.execute(sa.text("SELECT name FROM skills WHERE is_active = true")).scalar_one()
            == "artifact-authoring"
        )
        assert (
            connection.execute(
                sa.text("SELECT path FROM skill_files WHERE skill_id = CAST(:new_id AS uuid)"),
                {"new_id": migration._NEW_ID},
            ).scalar_one()
            == "references/render-spec.md"
        )
        assert (
            connection.execute(
                sa.text(
                    "SELECT agent_id FROM agent_skills WHERE skill_id = CAST(:new_id AS uuid) AND is_active = true"
                ),
                {"new_id": migration._NEW_ID},
            ).scalar_one()
            == "agent-1"
        )
        assert (
            connection.execute(
                sa.text("SELECT is_active FROM agent_skills WHERE skill_id = CAST(:old_id AS uuid)"),
                {"old_id": migration._OLD_ID},
            ).scalar_one()
            is False
        )

    engine.dispose()


@pytest.mark.parametrize(
    ("skill_id", "skill_name", "error"),
    [
        ("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "artifact-authoring", "not the expected system skill"),
        ("7281b1fb-d40a-5990-aee2-5cf01f08e24b", "another-skill", "expected new skill ID"),
    ],
)
def test_upgrade_rejects_noncanonical_new_skill_identity(
    monkeypatch: pytest.MonkeyPatch,
    skill_id: str,
    skill_name: str,
    error: str,
) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0175_rename_artifact_authoring_skill"))
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "CREATE TEMP TABLE skills (id uuid PRIMARY KEY, name text UNIQUE NOT NULL, "
                "is_system_skill boolean NOT NULL, is_active boolean NOT NULL)"
            )
        )
        connection.execute(
            sa.text(
                "INSERT INTO skills (id, name, is_system_skill, is_active) "
                "VALUES (CAST(:skill_id AS uuid), :skill_name, true, true)"
            ),
            {"skill_id": skill_id, "skill_name": skill_name},
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        with pytest.raises(RuntimeError, match=error):
            migration.upgrade()

    engine.dispose()
