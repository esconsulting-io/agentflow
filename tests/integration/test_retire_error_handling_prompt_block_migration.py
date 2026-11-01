"""PostgreSQL proof for retiring the error_handling prompt block from tenant data."""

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
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def test_upgrade_removes_only_retired_error_handling_selections_and_agent_snapshots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0283_retire_error_handling_prompt_block"))
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                """
                CREATE TEMP TABLE prompt_configs (
                    id TEXT PRIMARY KEY,
                    block_ids JSONB,
                    revision INTEGER NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                ) ON COMMIT DROP
                """
            )
        )
        connection.execute(
            sa.text(
                """
                CREATE TEMP TABLE prompt_blocks (
                    name TEXT NOT NULL,
                    owner_agent_id TEXT
                ) ON COMMIT DROP
                """
            )
        )
        connection.execute(
            sa.text(
                """
                INSERT INTO prompt_configs (id, block_ids, revision)
                VALUES
                    ('mixed', CAST(:mixed AS JSONB), 1),
                    ('untouched', CAST(:untouched AS JSONB), 4),
                    ('retired-only', CAST(:retired_only AS JSONB), 2),
                    ('malformed-null', NULL, 6),
                    ('empty', '[]'::JSONB, 8)
                """
            ),
            {
                "mixed": json.dumps(["execution_protocol", "error_handling", "citations"]),
                "untouched": json.dumps(["execution_protocol", "tenant_error_rules"]),
                "retired_only": json.dumps(["error_handling"]),
            },
        )
        connection.execute(
            sa.text(
                """
                INSERT INTO prompt_blocks (name, owner_agent_id)
                VALUES
                    ('error_handling', 'agent-a'),
                    ('error_handling', 'agent-b'),
                    ('error_handling', NULL),
                    ('citations', 'agent-a'),
                    ('tenant_error_rules', NULL)
                """
            )
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        migration.upgrade()
        configs = {
            row.id: {"block_ids": row.block_ids, "revision": row.revision}
            for row in connection.execute(sa.text("SELECT id, block_ids, revision FROM prompt_configs ORDER BY id"))
        }
        blocks = [
            (row.name, row.owner_agent_id)
            for row in connection.execute(
                sa.text("SELECT name, owner_agent_id FROM prompt_blocks ORDER BY name, owner_agent_id NULLS FIRST")
            )
        ]

    engine.dispose()

    assert configs == {
        "empty": {"block_ids": [], "revision": 8},
        "malformed-null": {"block_ids": None, "revision": 6},
        "mixed": {"block_ids": ["execution_protocol", "citations"], "revision": 2},
        "retired-only": {"block_ids": [], "revision": 3},
        "untouched": {"block_ids": ["execution_protocol", "tenant_error_rules"], "revision": 4},
    }
    assert blocks == [
        ("citations", "agent-a"),
        ("error_handling", None),
        ("tenant_error_rules", None),
    ]
