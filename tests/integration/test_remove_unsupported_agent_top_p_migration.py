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


def test_upgrade_removes_only_unsupported_top_p_values(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0200_remove_unsupported_agent_top_p"))
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                """
                CREATE TEMP TABLE agents (
                    id TEXT PRIMARY KEY,
                    llm_config JSON NOT NULL DEFAULT
                        '{"model": "openai/gpt-5.4", "top_p": 1.0}'::json,
                    updated_at TIMESTAMP NOT NULL DEFAULT now()
                ) ON COMMIT DROP
                """
            )
        )
        connection.execute(
            sa.text(
                """
                INSERT INTO agents (id, llm_config)
                VALUES (:id, CAST(:llm_config AS JSON))
                """
            ),
            [
                {
                    "id": "direct-gpt-54",
                    "llm_config": json.dumps({"model": "openai/gpt-5.4", "top_p": 0.8, "temperature": 1}),
                },
                {
                    "id": "direct-gpt-55",
                    "llm_config": json.dumps({"model": "openai/gpt-5.5", "top_p": 0.8}),
                },
                {
                    "id": "direct-claude-opus-47",
                    "llm_config": json.dumps({"model": "anthropic/claude-opus-4-7", "top_p": 0.8}),
                },
                {
                    "id": "direct-claude-opus-48",
                    "llm_config": json.dumps({"model": "anthropic/claude-opus-4-8", "top_p": 0.8}),
                },
                {
                    "id": "openrouter-gpt-54",
                    "llm_config": json.dumps({"model": "openrouter/openai/gpt-5.4", "top_p": 0.8}),
                },
                {
                    "id": "openrouter-claude-opus-48",
                    "llm_config": json.dumps({"model": "openrouter/anthropic/claude-opus-4.8", "top_p": 0.8}),
                },
                {
                    "id": "direct-gpt-54-nano",
                    "llm_config": json.dumps({"model": "openai/gpt-5.4-nano", "top_p": 0.8}),
                },
                {
                    "id": "without-top-p",
                    "llm_config": json.dumps({"model": "openai/gpt-5.4"}),
                },
            ],
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        connection.execute(sa.text("INSERT INTO agents (id) VALUES ('new-default')"))
        migrated = dict(connection.execute(sa.text("SELECT id, llm_config FROM agents ORDER BY id")).all())

    engine.dispose()

    assert migrated == {
        "direct-claude-opus-47": {"model": "anthropic/claude-opus-4-7"},
        "direct-claude-opus-48": {"model": "anthropic/claude-opus-4-8"},
        "direct-gpt-54": {"model": "openai/gpt-5.4", "temperature": 1},
        "direct-gpt-54-nano": {"model": "openai/gpt-5.4-nano", "top_p": 0.8},
        "direct-gpt-55": {"model": "openai/gpt-5.5"},
        "new-default": {
            "model": "openai/gpt-5.4",
            "temperature": 1.0,
            "max_tokens": 16384,
            "frequency_penalty": 0.0,
            "presence_penalty": 0.0,
        },
        "openrouter-claude-opus-48": {"model": "openrouter/anthropic/claude-opus-4.8"},
        "openrouter-gpt-54": {"model": "openrouter/openai/gpt-5.4", "top_p": 0.8},
        "without-top-p": {"model": "openai/gpt-5.4"},
    }
