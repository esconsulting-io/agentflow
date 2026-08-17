"""PostgreSQL proof for automatic legacy prompt retirement and preservation."""

from __future__ import annotations

import hashlib
import importlib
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
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def _create_prompt_tables(connection: sa.Connection) -> None:
    connection.execute(
        sa.text(
            "CREATE TEMP TABLE agents ("
            "id text PRIMARY KEY, name text NOT NULL, is_system_agent boolean NOT NULL"
            ") ON COMMIT PRESERVE ROWS"
        )
    )
    connection.execute(
        sa.text(
            "CREATE TEMP TABLE prompt_blocks ("
            "id text PRIMARY KEY, name text NOT NULL, owner_agent_id text, body text, "
            "enabled boolean NOT NULL, is_active boolean NOT NULL, revision integer NOT NULL, "
            "updated_at timestamptz NOT NULL DEFAULT now()"
            ") ON COMMIT PRESERVE ROWS"
        )
    )
    connection.execute(
        sa.text(
            "CREATE TEMP TABLE prompt_configs ("
            "id text PRIMARY KEY, agent_id text NOT NULL, block_ids jsonb NOT NULL, revision integer NOT NULL, "
            "updated_at timestamptz NOT NULL DEFAULT now()"
            ") ON COMMIT PRESERVE ROWS"
        )
    )


def _migration(connection: sa.Connection, monkeypatch: pytest.MonkeyPatch):
    migration = importlib.reload(importlib.import_module("migrations.versions.0174_retire_legacy_prompt_blocks"))
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
    return migration


def test_upgrade_retires_released_defaults_and_preserves_user_content(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = sa.create_engine(_sync_url())
    system_agent_id = RealTestDataFactory.create_unique_id("system-agent")
    user_agent_id = RealTestDataFactory.create_unique_id("user-agent")
    system_agent_name = RealTestDataFactory.create_unique_id("SystemAgent")
    system_body = "Released framework system prompt"
    user_role_body = "Keep this tenant-authored role exactly."
    user_instructions_body = "Keep these tenant-authored instructions exactly."
    system_block_id = RealTestDataFactory.create_unique_id("system-block")
    user_role_block_id = RealTestDataFactory.create_unique_id("user-role-block")
    user_instructions_block_id = RealTestDataFactory.create_unique_id("user-instructions-block")
    system_config_id = RealTestDataFactory.create_unique_id("system-config")
    user_config_id = RealTestDataFactory.create_unique_id("user-config")

    with engine.begin() as connection:
        _create_prompt_tables(connection)
        connection.execute(
            sa.text(
                "INSERT INTO agents (id, name, is_system_agent) VALUES "
                "(:system_id, :system_name, true), (:user_id, :user_name, false)"
            ),
            {
                "system_id": system_agent_id,
                "system_name": system_agent_name,
                "user_id": user_agent_id,
                "user_name": RealTestDataFactory.create_unique_id("UserAgent"),
            },
        )
        connection.execute(
            sa.text(
                "INSERT INTO prompt_blocks "
                "(id, name, owner_agent_id, body, enabled, is_active, revision) VALUES "
                "(:system_block_id, 'legacy_system_prompt', :system_id, :system_body, true, true, 1), "
                "(:user_role_block_id, 'legacy_system_prompt', :user_id, :user_role_body, true, true, 2), "
                "(:user_instructions_block_id, 'legacy_custom_instructions', :user_id, "
                ":user_instructions_body, true, true, 3)"
            ),
            {
                "system_block_id": system_block_id,
                "system_id": system_agent_id,
                "system_body": system_body,
                "user_role_block_id": user_role_block_id,
                "user_id": user_agent_id,
                "user_role_body": user_role_body,
                "user_instructions_block_id": user_instructions_block_id,
                "user_instructions_body": user_instructions_body,
            },
        )
        connection.execute(
            sa.text(
                "INSERT INTO prompt_configs (id, agent_id, block_ids, revision) VALUES "
                '(:system_config_id, :system_id, \'["legacy_system_prompt", "communication"]\'::jsonb, 4), '
                "(:user_config_id, :user_id, "
                '\'["legacy_system_prompt", "legacy_custom_instructions", "about_user"]\'::jsonb, 5)'
            ),
            {
                "system_config_id": system_config_id,
                "system_id": system_agent_id,
                "user_config_id": user_config_id,
                "user_id": user_agent_id,
            },
        )
        migration = _migration(connection, monkeypatch)
        monkeypatch.setattr(
            migration,
            "_RELEASED_SYSTEM_PROMPT_FINGERPRINTS",
            {system_agent_name: frozenset({hashlib.sha256(system_body.encode()).hexdigest()})},
        )

        migration.upgrade()

        configs = dict(connection.execute(sa.text("SELECT id, block_ids FROM prompt_configs ORDER BY id")).all())
        assert configs[system_config_id] == ["communication"]
        assert configs[user_config_id] == ["role", "instructions", "about_user"]
        assert (
            connection.execute(
                sa.text("SELECT revision FROM prompt_configs WHERE id = :id"), {"id": system_config_id}
            ).scalar_one()
            == 5
        )
        assert (
            connection.execute(
                sa.text("SELECT revision FROM prompt_configs WHERE id = :id"), {"id": user_config_id}
            ).scalar_one()
            == 6
        )

        system_row = connection.execute(
            sa.text("SELECT body, enabled, is_active, revision FROM prompt_blocks WHERE id = :id"),
            {"id": system_block_id},
        ).one()
        assert system_row == (system_body, False, False, 2)
        user_rows = connection.execute(
            sa.text(
                "SELECT name, body, enabled, is_active, revision FROM prompt_blocks "
                "WHERE owner_agent_id = :owner_id ORDER BY name"
            ),
            {"owner_id": user_agent_id},
        ).all()
        assert user_rows == [
            ("instructions", user_instructions_body, True, True, 4),
            ("role", user_role_body, True, True, 3),
        ]

    engine.dispose()


def test_upgrade_retires_unreferenced_released_system_block(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = sa.create_engine(_sync_url())
    system_agent_id = RealTestDataFactory.create_unique_id("system-agent")
    system_agent_name = RealTestDataFactory.create_unique_id("SystemAgent")
    system_block_id = RealTestDataFactory.create_unique_id("system-block")
    system_body = "Released but no longer selected framework prompt"

    with engine.begin() as connection:
        _create_prompt_tables(connection)
        connection.execute(
            sa.text("INSERT INTO agents (id, name, is_system_agent) VALUES (:id, :name, true)"),
            {"id": system_agent_id, "name": system_agent_name},
        )
        connection.execute(
            sa.text(
                "INSERT INTO prompt_blocks "
                "(id, name, owner_agent_id, body, enabled, is_active, revision) "
                "VALUES (:block_id, 'legacy_system_prompt', :agent_id, :body, true, true, 1)"
            ),
            {"block_id": system_block_id, "agent_id": system_agent_id, "body": system_body},
        )
        migration = _migration(connection, monkeypatch)
        monkeypatch.setattr(
            migration,
            "_RELEASED_SYSTEM_PROMPT_FINGERPRINTS",
            {system_agent_name: frozenset({hashlib.sha256(system_body.encode()).hexdigest()})},
        )

        migration.upgrade()

        assert connection.execute(
            sa.text("SELECT enabled, is_active, revision FROM prompt_blocks WHERE id = :id"),
            {"id": system_block_id},
        ).one() == (False, False, 2)

    engine.dispose()


def test_upgrade_refuses_unknown_system_prompt_without_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = sa.create_engine(_sync_url())
    system_agent_id = RealTestDataFactory.create_unique_id("system-agent")
    system_block_id = RealTestDataFactory.create_unique_id("system-block")
    system_config_id = RealTestDataFactory.create_unique_id("system-config")

    with engine.begin() as connection:
        _create_prompt_tables(connection)
        connection.execute(
            sa.text("INSERT INTO agents (id, name, is_system_agent) VALUES (:id, :name, true)"),
            {"id": system_agent_id, "name": RealTestDataFactory.create_unique_id("SystemAgent")},
        )
        connection.execute(
            sa.text(
                "INSERT INTO prompt_blocks "
                "(id, name, owner_agent_id, body, enabled, is_active, revision) "
                "VALUES (:block_id, 'legacy_system_prompt', :agent_id, :body, true, true, 1)"
            ),
            {
                "block_id": system_block_id,
                "agent_id": system_agent_id,
                "body": "Tenant-edited system content must not be discarded.",
            },
        )
        connection.execute(
            sa.text(
                "INSERT INTO prompt_configs (id, agent_id, block_ids, revision) "
                "VALUES (:config_id, :agent_id, '[\"legacy_system_prompt\"]'::jsonb, 1)"
            ),
            {"config_id": system_config_id, "agent_id": system_agent_id},
        )
        migration = _migration(connection, monkeypatch)

        with pytest.raises(RuntimeError, match="does not match a released framework default"):
            migration.upgrade()

        assert connection.execute(
            sa.text("SELECT enabled, is_active, revision FROM prompt_blocks WHERE id = :id"),
            {"id": system_block_id},
        ).one() == (True, True, 1)
        assert connection.execute(
            sa.text("SELECT block_ids FROM prompt_configs WHERE id = :id"), {"id": system_config_id}
        ).scalar_one() == ["legacy_system_prompt"]

    engine.dispose()


@pytest.mark.parametrize(
    ("legacy_name", "target_name"),
    [("legacy_system_prompt", "role"), ("legacy_custom_instructions", "instructions")],
)
def test_upgrade_refuses_user_prompt_rename_collisions(
    monkeypatch: pytest.MonkeyPatch,
    legacy_name: str,
    target_name: str,
) -> None:
    engine = sa.create_engine(_sync_url())
    user_agent_id = RealTestDataFactory.create_unique_id("user-agent")

    with engine.begin() as connection:
        _create_prompt_tables(connection)
        connection.execute(
            sa.text("INSERT INTO agents (id, name, is_system_agent) VALUES (:id, :name, false)"),
            {"id": user_agent_id, "name": RealTestDataFactory.create_unique_id("UserAgent")},
        )
        connection.execute(
            sa.text(
                "INSERT INTO prompt_blocks "
                "(id, name, owner_agent_id, body, enabled, is_active, revision) VALUES "
                "(:legacy_id, :legacy_name, :agent_id, :legacy_body, true, true, 1), "
                "(:target_id, :target_name, :agent_id, :target_body, true, true, 1)"
            ),
            {
                "legacy_id": RealTestDataFactory.create_unique_id("legacy-block"),
                "legacy_name": legacy_name,
                "agent_id": user_agent_id,
                "legacy_body": "Legacy user content",
                "target_id": RealTestDataFactory.create_unique_id("target-block"),
                "target_name": target_name,
                "target_body": "Existing target content",
            },
        )
        migration = _migration(connection, monkeypatch)

        with pytest.raises(RuntimeError, match="Prompt block rename collision"):
            migration.upgrade()

        assert connection.execute(
            sa.text("SELECT name FROM prompt_blocks WHERE owner_agent_id = :id ORDER BY name"),
            {"id": user_agent_id},
        ).scalars().all() == sorted([legacy_name, target_name])

    engine.dispose()


def test_upgrade_refuses_config_that_would_duplicate_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = sa.create_engine(_sync_url())
    user_agent_id = RealTestDataFactory.create_unique_id("user-agent")
    config_id = RealTestDataFactory.create_unique_id("prompt-config")

    with engine.begin() as connection:
        _create_prompt_tables(connection)
        connection.execute(
            sa.text("INSERT INTO agents (id, name, is_system_agent) VALUES (:id, :name, false)"),
            {"id": user_agent_id, "name": RealTestDataFactory.create_unique_id("UserAgent")},
        )
        connection.execute(
            sa.text(
                "INSERT INTO prompt_blocks "
                "(id, name, owner_agent_id, body, enabled, is_active, revision) "
                "VALUES (:id, 'legacy_custom_instructions', :agent_id, :body, true, true, 1)"
            ),
            {
                "id": RealTestDataFactory.create_unique_id("legacy-block"),
                "agent_id": user_agent_id,
                "body": "Preserve these instructions",
            },
        )
        connection.execute(
            sa.text(
                "INSERT INTO prompt_configs (id, agent_id, block_ids, revision) "
                'VALUES (:id, :agent_id, \'["legacy_custom_instructions", "instructions"]\'::jsonb, 1)'
            ),
            {"id": config_id, "agent_id": user_agent_id},
        )
        migration = _migration(connection, monkeypatch)

        with pytest.raises(RuntimeError, match="would contain duplicate block ids"):
            migration.upgrade()

        assert connection.execute(
            sa.text("SELECT block_ids FROM prompt_configs WHERE id = :id"), {"id": config_id}
        ).scalar_one() == ["legacy_custom_instructions", "instructions"]

    engine.dispose()
