"""PostgreSQL proof for the data-provenance prompt-block rename."""

from __future__ import annotations

import importlib
import json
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


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def _create_tables(connection: sa.Connection) -> None:
    connection.execute(
        sa.text(
            "CREATE TEMP TABLE prompt_blocks ("
            "id text PRIMARY KEY, name text NOT NULL, owner_agent_id text, revision integer NOT NULL, "
            "is_active boolean NOT NULL, updated_at timestamptz NOT NULL DEFAULT now()"
            ") ON COMMIT PRESERVE ROWS"
        )
    )
    connection.execute(
        sa.text(
            "CREATE TEMP TABLE prompt_configs ("
            "id text PRIMARY KEY, block_ids jsonb NOT NULL, revision integer NOT NULL, "
            "updated_at timestamptz NOT NULL DEFAULT now()"
            ") ON COMMIT PRESERVE ROWS"
        )
    )


def test_upgrade_renames_rows_and_saved_compositions(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0173_data_provenance_prompt_block"))
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        _create_tables(connection)
        connection.execute(
            sa.text(
                "INSERT INTO prompt_blocks (id, name, owner_agent_id, revision, is_active) VALUES "
                "('shared', 'context_model', NULL, 1, true), "
                "('similar', 'context_model_notes', NULL, 1, true)"
            )
        )
        connection.execute(
            sa.text("INSERT INTO prompt_configs (id, block_ids, revision) VALUES ('config-1', CAST(:ids AS jsonb), 1)"),
            {"ids": json.dumps(["instructions", "context_model", "context_model_notes"])},
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()

        assert connection.execute(sa.text("SELECT name FROM prompt_blocks ORDER BY id")).scalars().all() == [
            "data_provenance",
            "context_model_notes",
        ]
        assert connection.execute(
            sa.text("SELECT block_ids FROM prompt_configs WHERE id = 'config-1'")
        ).scalar_one() == ["instructions", "data_provenance", "context_model_notes"]

    engine.dispose()


def test_upgrade_rejects_an_active_rename_collision_before_writing(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0173_data_provenance_prompt_block"))
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        _create_tables(connection)
        connection.execute(
            sa.text(
                "INSERT INTO prompt_blocks (id, name, owner_agent_id, revision, is_active) VALUES "
                "('old', 'context_model', 'agent-1', 1, true), "
                "('new', 'data_provenance', 'agent-1', 1, true)"
            )
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        with pytest.raises(RuntimeError, match="active data_provenance block already exists"):
            migration.upgrade()

        assert connection.execute(sa.text("SELECT name FROM prompt_blocks ORDER BY id")).scalars().all() == [
            "data_provenance",
            "context_model",
        ]

    engine.dispose()


def test_upgrade_rejects_cross_scope_shadowing_before_writing(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0173_data_provenance_prompt_block"))
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        _create_tables(connection)
        connection.execute(
            sa.text(
                "INSERT INTO prompt_blocks (id, name, owner_agent_id, revision, is_active) VALUES "
                "('shared', 'context_model', NULL, 1, true), "
                "('owned', 'data_provenance', 'agent-1', 1, true)"
            )
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        with pytest.raises(RuntimeError, match="shared and agent-owned blocks would shadow"):
            migration.upgrade()

        assert connection.execute(sa.text("SELECT name FROM prompt_blocks ORDER BY id")).scalars().all() == [
            "data_provenance",
            "context_model",
        ]

    engine.dispose()
