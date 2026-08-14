"""PostgreSQL proof for retiring the configurable About You prompt block."""

from __future__ import annotations

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
]


def _sync_url() -> str:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        pytest.fail("DATABASE_URL is required for the migration integration gate")
    return parse_database_url(database_url).connection_string.replace("+asyncpg", "+psycopg")


def _create_prompt_tables(connection: sa.Connection) -> None:
    connection.execute(
        sa.text(
            "CREATE TEMP TABLE prompt_blocks ("
            "id text PRIMARY KEY, name text NOT NULL, owner_agent_id text, block_type text NOT NULL, "
            "enabled boolean NOT NULL, is_active boolean NOT NULL, revision integer NOT NULL, "
            "updated_at timestamptz NOT NULL DEFAULT now()"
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


def _migration(connection: sa.Connection, monkeypatch: pytest.MonkeyPatch):
    migration = importlib.reload(importlib.import_module("migrations.versions.0182_move_about_user_into_current_user"))
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
    return migration


def test_upgrade_removes_about_user_assignments_and_retires_reserved_block_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = sa.create_engine(_sync_url())
    config_id = RealTestDataFactory.create_unique_id("prompt-config")
    untouched_config_id = RealTestDataFactory.create_unique_id("untouched-prompt-config")
    shared_block_id = RealTestDataFactory.create_unique_id("shared-about-user")
    owned_block_id = RealTestDataFactory.create_unique_id("owned-about-user")
    owned_agent_id = RealTestDataFactory.create_unique_id("owned-agent")

    with engine.begin() as connection:
        _create_prompt_tables(connection)
        connection.execute(
            sa.text(
                "INSERT INTO prompt_blocks "
                "(id, name, owner_agent_id, block_type, enabled, is_active, revision) VALUES "
                "(:shared_id, 'about_user', NULL, 'dynamic', true, true, 1), "
                "(:owned_id, 'about_user', :owned_agent_id, 'dynamic', true, true, 1)"
            ),
            {"shared_id": shared_block_id, "owned_id": owned_block_id, "owned_agent_id": owned_agent_id},
        )
        connection.execute(
            sa.text("INSERT INTO prompt_configs (id, block_ids, revision) VALUES (:id, CAST(:block_ids AS jsonb), 4)"),
            {"id": config_id, "block_ids": json.dumps(["role", "about_user", "instructions"])},
        )
        connection.execute(
            sa.text("INSERT INTO prompt_configs (id, block_ids, revision) VALUES (:id, CAST(:block_ids AS jsonb), 7)"),
            {"id": untouched_config_id, "block_ids": json.dumps(["role", "instructions"])},
        )

        _migration(connection, monkeypatch).upgrade()

        config = connection.execute(
            sa.text("SELECT block_ids, revision FROM prompt_configs WHERE id = :id"),
            {"id": config_id},
        ).one()
        assert config == (["role", "instructions"], 5)

        untouched_config = connection.execute(
            sa.text("SELECT block_ids, revision FROM prompt_configs WHERE id = :id"),
            {"id": untouched_config_id},
        ).one()
        assert untouched_config == (["role", "instructions"], 7)

        shared = connection.execute(
            sa.text("SELECT enabled, is_active, revision FROM prompt_blocks WHERE id = :id"),
            {"id": shared_block_id},
        ).one()
        assert shared == (False, False, 2)

        owned = connection.execute(
            sa.text("SELECT enabled, is_active, revision FROM prompt_blocks WHERE id = :id"),
            {"id": owned_block_id},
        ).one()
        assert owned == (False, False, 2)

    engine.dispose()


def test_upgrade_rejects_malformed_prompt_config(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = sa.create_engine(_sync_url())
    config_id = RealTestDataFactory.create_unique_id("malformed-prompt-config")

    with engine.begin() as connection:
        _create_prompt_tables(connection)
        connection.execute(
            sa.text("INSERT INTO prompt_configs (id, block_ids, revision) VALUES (:id, CAST(:block_ids AS jsonb), 1)"),
            {"id": config_id, "block_ids": json.dumps({"about_user": True})},
        )

        with pytest.raises(RuntimeError, match="block_ids must be a string array"):
            _migration(connection, monkeypatch).upgrade()

    engine.dispose()
