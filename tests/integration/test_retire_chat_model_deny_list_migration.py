from __future__ import annotations

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def test_upgrade_removes_chat_denies_and_preserves_non_chat_restrictions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0162_retire_chat_model_deny_list"))
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                """
                CREATE TEMP TABLE tenant_config (
                    id TEXT PRIMARY KEY,
                    llm_disabled_models JSONB NOT NULL
                ) ON COMMIT DROP
                """
            )
        )
        connection.execute(
            sa.text(
                """
                INSERT INTO tenant_config (id, llm_disabled_models)
                VALUES
                    ('mixed', CAST(:mixed AS JSONB)),
                    ('chat-only', CAST(:chat_only AS JSONB)),
                    ('empty', '[]'::jsonb)
                """
            ),
            {
                "mixed": json.dumps(
                    [
                        "openai/gpt-5.4",
                        "openai/text-embedding-3-large",
                        "openrouter/cohere/rerank-v3.5",
                    ]
                ),
                "chat_only": json.dumps(["openrouter/moonshotai/kimi-k3"]),
            },
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        rows = dict(connection.execute(sa.text("SELECT id, llm_disabled_models FROM tenant_config ORDER BY id")).all())

    engine.dispose()

    assert rows == {
        "chat-only": [],
        "empty": [],
        "mixed": ["openai/text-embedding-3-large", "openrouter/cohere/rerank-v3.5"],
    }
