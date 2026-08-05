"""PostgreSQL proof that retired prompt imports disappear without changing current blocks."""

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


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def test_upgrade_retires_only_unreferenced_legacy_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0174_retire_legacy_prompt_blocks"))
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "CREATE TEMP TABLE prompt_blocks ("
                "name text PRIMARY KEY, enabled boolean NOT NULL, is_active boolean NOT NULL, "
                "revision integer NOT NULL, updated_at timestamptz NOT NULL DEFAULT now()"
                ") ON COMMIT PRESERVE ROWS"
            )
        )
        connection.execute(
            sa.text(
                "CREATE TEMP TABLE prompt_configs ("
                "id text PRIMARY KEY, block_ids jsonb NOT NULL"
                ") ON COMMIT PRESERVE ROWS"
            )
        )
        connection.execute(
            sa.text(
                "INSERT INTO prompt_blocks (name, enabled, is_active, revision) VALUES "
                "('legacy_system_prompt', true, true, 1), "
                "('legacy_custom_instructions', true, true, 1), "
                "('instructions', true, true, 1)"
            )
        )
        connection.execute(
            sa.text("INSERT INTO prompt_configs (id, block_ids) VALUES ('config-1', '[\"instructions\"]'::jsonb)")
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()

        assert connection.execute(
            sa.text("SELECT name FROM prompt_blocks WHERE is_active = true ORDER BY name")
        ).scalars().all() == ["instructions"]
        assert (
            connection.execute(
                sa.text("SELECT count(*) FROM prompt_blocks WHERE is_active = false AND enabled = false")
            ).scalar_one()
            == 2
        )

    engine.dispose()


def test_upgrade_refuses_to_retire_selected_legacy_content(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0174_retire_legacy_prompt_blocks"))
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "CREATE TEMP TABLE prompt_blocks ("
                "name text PRIMARY KEY, enabled boolean NOT NULL, is_active boolean NOT NULL, "
                "revision integer NOT NULL, updated_at timestamptz NOT NULL DEFAULT now()"
                ") ON COMMIT PRESERVE ROWS"
            )
        )
        connection.execute(sa.text("CREATE TEMP TABLE prompt_configs (id text PRIMARY KEY, block_ids jsonb NOT NULL)"))
        connection.execute(
            sa.text(
                "INSERT INTO prompt_blocks (name, enabled, is_active, revision) "
                "VALUES ('legacy_system_prompt', true, true, 1)"
            )
        )
        connection.execute(
            sa.text(
                "INSERT INTO prompt_configs (id, block_ids) VALUES ('config-1', '[\"legacy_system_prompt\"]'::jsonb)"
            )
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        with pytest.raises(RuntimeError, match="config-1.*legacy_system_prompt"):
            migration.upgrade()

        assert connection.execute(
            sa.text("SELECT is_active FROM prompt_blocks WHERE name = 'legacy_system_prompt'")
        ).scalar_one()

    engine.dispose()
