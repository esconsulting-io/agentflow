"""PostgreSQL proof for repairing prompt configurations with retired blocks."""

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


def test_upgrade_removes_only_retired_framework_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0206_repair_retired_prompt_assignments"))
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
                INSERT INTO prompt_configs (id, block_ids, revision)
                VALUES
                    ('mixed', CAST(:mixed AS JSONB), 1),
                    ('extension-only', CAST(:extension_only AS JSONB), 4),
                    ('retired-only', CAST(:retired_only AS JSONB), 2),
                    ('malformed-null', NULL, 6),
                    ('empty', '[]'::JSONB, 8)
                """
            ),
            {
                "mixed": json.dumps(["crm_context", "crm_user_summary", "role", "crm_mappings"]),
                "extension_only": json.dumps(["crm_context", "tasks_overview"]),
                "retired_only": json.dumps(["crm_user_summary", "crm_mappings"]),
            },
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        rows = {
            row.id: {"block_ids": row.block_ids, "revision": row.revision}
            for row in connection.execute(sa.text("SELECT id, block_ids, revision FROM prompt_configs ORDER BY id"))
        }

    engine.dispose()

    assert rows == {
        "empty": {"block_ids": [], "revision": 8},
        "extension-only": {"block_ids": ["crm_context", "tasks_overview"], "revision": 4},
        "mixed": {"block_ids": ["crm_context", "role"], "revision": 2},
        "malformed-null": {"block_ids": None, "revision": 6},
        "retired-only": {"block_ids": [], "revision": 3},
    }
