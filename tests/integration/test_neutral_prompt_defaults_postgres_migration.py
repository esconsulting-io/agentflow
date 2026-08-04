"""PostgreSQL proof for neutral prompt-default migration ownership."""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa
import yaml

from framework.database.connection import parse_database_url

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def _create_tables(connection: sa.Connection, *, config_revision_type: str = "integer") -> None:
    connection.execute(
        sa.text(
            """
            CREATE TEMP TABLE prompt_blocks (
                id text PRIMARY KEY, name text NOT NULL, owner_agent_id text,
                description text NOT NULL, message text NOT NULL, block_type text NOT NULL,
                mode text NOT NULL, scope text NOT NULL, tags jsonb NOT NULL,
                order_index integer, ttl integer, body text NOT NULL, enabled boolean NOT NULL,
                is_active boolean NOT NULL, revision integer NOT NULL, updated_at timestamptz NOT NULL DEFAULT now()
            ) ON COMMIT PRESERVE ROWS
            """
        )
    )
    connection.execute(
        sa.text(
            f"""
            CREATE TEMP TABLE prompt_configs (
                id text PRIMARY KEY, agent_id text NOT NULL, block_ids jsonb NOT NULL,
                revision {config_revision_type} NOT NULL, updated_at timestamptz NOT NULL DEFAULT now()
            ) ON COMMIT PRESERVE ROWS
            """
        )
    )


def _insert_block(
    connection: sa.Connection,
    *,
    row_id: str,
    name: str,
    owner: str | None,
    body: str,
    description: str,
) -> None:
    connection.execute(
        sa.text(
            """
            INSERT INTO prompt_blocks (
                id, name, owner_agent_id, description, message, block_type, mode, scope,
                tags, order_index, ttl, body, enabled, is_active, revision
            ) VALUES (
                :id, :name, :owner, :description, 'system', 'static', 'cached', 'conversation',
                '[]'::jsonb, 25, NULL, :body, true, true, 1
            )
            """
        ),
        {"id": row_id, "name": name, "owner": owner, "description": description, "body": body},
    )


def test_upgrade_migrates_shared_and_owned_rows_atomically(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0171_neutral_agent_prompt_defaults"))
    source = Path("tests/fixtures/prompts/sub_agent_context_latest.md").read_text()
    _opening, frontmatter, raw_body = source.split("---", 2)
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        _create_tables(connection)
        _insert_block(
            connection,
            row_id="shared-core",
            name="instructions",
            owner=None,
            body="Core execution protocol",
            description="Core instructions",
        )
        _insert_block(
            connection,
            row_id="released-context",
            name="sub_agent_context",
            owner="agent-a",
            body=raw_body.lstrip("\n").rstrip(),
            description=f"{yaml.safe_load(frontmatter)['description']} (library copy changed)",
        )
        connection.execute(
            sa.text(
                "INSERT INTO prompt_configs (id, agent_id, block_ids, revision) "
                "VALUES ('config-a', 'agent-a', CAST(:ids AS jsonb), 1)"
            ),
            {"ids": json.dumps(["instructions", "sub_agent_context"])},
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()

        rows = {
            row.id: row
            for row in connection.execute(
                sa.text("SELECT id, name, enabled, is_active, revision FROM prompt_blocks ORDER BY id")
            ).mappings()
        }
        assert rows["shared-core"] == {
            "id": "shared-core",
            "name": "execution_protocol",
            "enabled": True,
            "is_active": True,
            "revision": 2,
        }
        assert rows["released-context"]["is_active"] is False
        assert rows["released-context"]["enabled"] is False
        assert connection.execute(
            sa.text("SELECT block_ids FROM prompt_configs WHERE id = 'config-a'")
        ).scalar_one() == ["execution_protocol"]

    engine.dispose()


def test_late_config_failure_rolls_back_prior_block_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0171_neutral_agent_prompt_defaults"))
    engine = sa.create_engine(_sync_url())

    with engine.connect() as connection:
        _create_tables(connection, config_revision_type="text")
        _insert_block(
            connection,
            row_id="shared-core",
            name="instructions",
            owner=None,
            body="Core execution protocol",
            description="Core instructions",
        )
        connection.execute(
            sa.text(
                "INSERT INTO prompt_configs (id, agent_id, block_ids, revision) "
                "VALUES ('config-a', 'agent-a', '[\"instructions\"]'::jsonb, '1')"
            )
        )
        connection.commit()
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        with pytest.raises(sa.exc.ProgrammingError), connection.begin():
            migration.upgrade()

        assert (
            connection.execute(sa.text("SELECT name FROM prompt_blocks WHERE id = 'shared-core'")).scalar_one()
            == "instructions"
        )

    engine.dispose()
