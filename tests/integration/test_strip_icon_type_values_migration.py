"""Stored ``icon_type`` keys are removed from tool configurations and Agent Lab candidates."""

from __future__ import annotations

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


def test_upgrade_strips_icon_type_and_keeps_every_other_value(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.import_module("agentflow_core.migrations.versions.0347_strip_icon_type_values")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    tool_configurations = {
        "mcp": {"icon": "plug-2", "icon_type": None, "mcp": {"server_id": "srv"}},
        "custom": {"icon": "bolt", "icon_type": "heroicon", "tags": ["a"]},
        "clean": {"icon": "bolt"},
        "empty": None,
    }
    candidate = {"id": "c1", "agent_id": "a1", "name": "MainAgent", "icon": "group", "conversation_id": "conv_1"}
    conversations = {
        "lab": (
            "agent_lab",
            {
                "agent_lab": {
                    "title_mode": "auto",
                    "candidates": [
                        {**candidate, "icon_type": "heroicon"},
                        {**candidate, "id": "c2"},
                        {**candidate, "id": "c3", "icon_type": None},
                    ],
                },
                "other": {"icon_type": "kept"},
            },
        ),
        "lab_clean": ("agent_lab", {"agent_lab": {"candidates": [candidate]}}),
        "chat": ("user_chat", {"agent_lab": {"candidates": [{**candidate, "icon_type": "heroicon"}]}}),
        "plain": ("agent_lab", {}),
    }

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("CREATE TEMP TABLE tools (name text PRIMARY KEY, configuration jsonb) ON COMMIT DROP")
            )
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE conversations (id text PRIMARY KEY, origin_type text NOT NULL, "
                    "extra_metadata jsonb NOT NULL) ON COMMIT DROP"
                )
            )
            connection.execute(
                sa.text("INSERT INTO tools VALUES (:name, CAST(:config AS jsonb))"),
                [
                    {"name": name, "config": None if config is None else json.dumps(config)}
                    for name, config in tool_configurations.items()
                ],
            )
            connection.execute(
                sa.text("INSERT INTO conversations VALUES (:id, :origin_type, CAST(:metadata AS jsonb))"),
                [
                    {"id": conversation_id, "origin_type": origin_type, "metadata": json.dumps(metadata)}
                    for conversation_id, (origin_type, metadata) in conversations.items()
                ],
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            migration.upgrade()
            migration.upgrade()

            tools = dict(connection.execute(sa.text("SELECT name, configuration FROM tools")).all())
            metadata = dict(connection.execute(sa.text("SELECT id, extra_metadata FROM conversations")).all())
    finally:
        engine.dispose()

    assert tools == {
        "mcp": {"icon": "plug-2", "mcp": {"server_id": "srv"}},
        "custom": {"icon": "bolt", "tags": ["a"]},
        "clean": {"icon": "bolt"},
        "empty": None,
    }
    assert metadata == {
        "lab": {
            "agent_lab": {
                "title_mode": "auto",
                "candidates": [candidate, {**candidate, "id": "c2"}, {**candidate, "id": "c3"}],
            },
            "other": {"icon_type": "kept"},
        },
        "lab_clean": {"agent_lab": {"candidates": [candidate]}},
        "chat": {"agent_lab": {"candidates": [{**candidate, "icon_type": "heroicon"}]}},
        "plain": {},
    }
