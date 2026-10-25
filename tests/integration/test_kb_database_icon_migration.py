"""Stored KB defaults change without touching custom icons or retrieval settings."""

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


def test_database_icon_migration_preserves_custom_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.import_module("migrations.versions.0254_kb_database_icon")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    generic_icons = ("book", "circle_stack", "knowledge_base", "knowledge-base")
    settings = {"chunk_size": 1200, "overlap_percentage": 0.15, "icon_color": "purple", "tags": ["enterprise"]}
    configs = {icon: {**settings, "icon": icon} for icon in (*generic_icons, "database", "web-crawl")}
    configs["missing"] = settings
    configs["sql-null"] = None
    tools = {
        "retrieval": {"icon": "circle_stack", "args_schema": {"query": "string"}},
        "list_knowledge_bases": {"icon": "book", "tags": ["search"]},
        "load_skill": {"icon": "book"},
        "custom_tool": {"icon": "circle_stack"},
    }

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("CREATE TEMP TABLE knowledge_bases (id text PRIMARY KEY, config jsonb) ON COMMIT DROP")
            )
            connection.execute(
                sa.text("CREATE TEMP TABLE tools (name text PRIMARY KEY, configuration jsonb) ON COMMIT DROP")
            )
            connection.execute(
                sa.text("CREATE TEMP TABLE mention_types (key text PRIMARY KEY, icon text) ON COMMIT DROP")
            )
            connection.execute(
                sa.text("INSERT INTO knowledge_bases VALUES (:id, CAST(:config AS jsonb))"),
                [
                    {"id": key, "config": json.dumps(value) if value is not None else None}
                    for key, value in configs.items()
                ],
            )
            connection.execute(
                sa.text("INSERT INTO tools VALUES (:name, CAST(:config AS jsonb))"),
                [{"name": name, "config": json.dumps(config)} for name, config in tools.items()],
            )
            connection.execute(sa.text("INSERT INTO mention_types VALUES ('knowledge_base', 'book'), ('wiki', 'book')"))
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            migration.upgrade()
            expected_configs = {
                **configs,
                **{icon: {**settings, "icon": "database"} for icon in (*generic_icons, "missing")},
            }
            expected_tools = {
                **tools,
                **{name: {**tools[name], "icon": "database"} for name in ("retrieval", "list_knowledge_bases")},
            }
            assert dict(connection.execute(sa.text("SELECT id, config FROM knowledge_bases")).all()) == expected_configs
            assert dict(connection.execute(sa.text("SELECT name, configuration FROM tools")).all()) == expected_tools
            assert dict(connection.execute(sa.text("SELECT key, icon FROM mention_types")).all()) == {
                "knowledge_base": "database",
                "wiki": "book",
            }

            # Re-running the metadata update and its inert downgrade cannot alter user choices.
            migration.upgrade()
            migration.downgrade()
            connection.execute(
                sa.text(
                    "UPDATE knowledge_bases SET config = jsonb_set(config, '{icon}', '\"folder\"'::jsonb) "
                    "WHERE id = 'book'"
                )
            )
            migration.upgrade()
            expected_configs["book"]["icon"] = "folder"
            assert dict(connection.execute(sa.text("SELECT id, config FROM knowledge_bases")).all()) == expected_configs
    finally:
        engine.dispose()
