"""PostgreSQL proof for the prompt-chip icon migration."""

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


def test_prompt_chip_icon_migration_preserves_override_semantics(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0147_prompt_chip_icons"))
    engine = sa.create_engine(_sync_url())
    original_override = [
        {"label": "First", "prompt": "first prompt"},
        {"label": "Second", "prompt": "second prompt"},
    ]

    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TEMP TABLE agents (id text PRIMARY KEY, prompt_chips jsonb)"))
        connection.execute(
            sa.text(
                """
                INSERT INTO agents (id, prompt_chips) VALUES
                    ('sql-null', NULL),
                    ('json-null', 'null'::jsonb),
                    ('empty', '[]'::jsonb),
                    ('override', CAST(:override AS jsonb))
                """
            ),
            {"override": json.dumps(original_override)},
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        upgraded = dict(connection.execute(sa.text("SELECT id, prompt_chips FROM agents")).all())

        assert upgraded["sql-null"] is None
        assert upgraded["json-null"] is None
        assert connection.execute(
            sa.text("SELECT prompt_chips IS NULL FROM agents WHERE id = 'json-null'")
        ).scalar_one()
        assert upgraded["empty"] == []
        assert upgraded["override"] == [{**chip, "icon": "chat"} for chip in original_override]

        migration.downgrade()
        downgraded = dict(connection.execute(sa.text("SELECT id, prompt_chips FROM agents")).all())

        assert downgraded["sql-null"] is None
        assert downgraded["json-null"] is None
        assert downgraded["empty"] == []
        assert downgraded["override"] == original_override

    engine.dispose()
