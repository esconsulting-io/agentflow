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
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def test_turn_budget_migration_moves_only_old_default_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Existing agents kept the old 10-turn budget after the default rose; explicit budgets must survive the move."""
    migration = importlib.reload(importlib.import_module("migrations.versions.0249_default_max_turns_20"))
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "CREATE TEMP TABLE agents (id TEXT PRIMARY KEY, max_turns INTEGER NOT NULL DEFAULT 10) ON COMMIT DROP"
            )
        )
        connection.execute(
            sa.text("INSERT INTO agents (id, max_turns) VALUES ('MainAgent', 10), ('custom', 10), ('explicit', 7)")
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        connection.execute(sa.text("INSERT INTO agents (id) VALUES ('created-after')"))
        upgraded = dict(connection.execute(sa.text("SELECT id, max_turns FROM agents")).all())
        migration.downgrade()
        downgraded = dict(connection.execute(sa.text("SELECT id, max_turns FROM agents")).all())

    engine.dispose()

    assert upgraded == {"MainAgent": 20, "custom": 20, "explicit": 7, "created-after": 20}
    assert downgraded == {"MainAgent": 10, "custom": 10, "explicit": 7, "created-after": 10}
