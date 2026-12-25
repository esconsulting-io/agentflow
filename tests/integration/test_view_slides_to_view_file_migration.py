"""Every view_slides assignment moves to view_file, keeping its source, state and config."""

from __future__ import annotations

import importlib
import json
import os
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]

_KB_MARKER = {"_managed_by_kb_capability": True}


def test_upgrade_moves_every_assignment_and_tenant_availability(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an assignment is dropped or rewritten, an existing view_file choice is overwritten, a view_slides
    assignment is left behind, the tools row is deleted, tenant availability is lost, or a rerun changes anything."""
    migration = importlib.import_module("agentflow_core.migrations.versions.0348_view_slides_to_view_file")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    view_slides = uuid.uuid4()
    other = uuid.uuid4()
    assignments = [
        ("main", view_slides, {}, True, "system_default"),
        ("kb-agent", view_slides, _KB_MARKER, True, "system_default"),
        ("user-added", view_slides, {"require_approval": True}, True, "user"),
        ("user-removed", view_slides, {}, False, "user"),
        ("main", other, {}, True, "system_default"),
    ]
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE tools (id uuid PRIMARY KEY, name text UNIQUE NOT NULL, source text NOT NULL, "
                    "available boolean NOT NULL DEFAULT true) ON COMMIT DROP"
                )
            )
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE agent_tools (agent_id text NOT NULL, tool_id uuid NOT NULL "
                    "REFERENCES tools(id) ON DELETE CASCADE, config jsonb NOT NULL, is_active boolean NOT NULL, "
                    "assignment_source text NOT NULL, PRIMARY KEY (agent_id, tool_id)) ON COMMIT DROP"
                )
            )
            connection.execute(
                sa.text("INSERT INTO tools (id, name, source, available) VALUES (:id, :name, 'system', :available)"),
                [
                    {"id": view_slides, "name": "view_slides", "available": False},
                    {"id": other, "name": "read_attachment", "available": True},
                ],
            )
            connection.execute(
                sa.text("INSERT INTO agent_tools VALUES (:agent, :tool, CAST(:config AS jsonb), :active, :source)"),
                [
                    {"agent": agent, "tool": tool, "config": json.dumps(config), "active": active, "source": source}
                    for agent, tool, config, active, source in assignments
                ],
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            migration.upgrade()
            migration.upgrade()

            tools = {
                row.name: (row.id, row.source, row.available)
                for row in connection.execute(sa.text("SELECT id, name, source, available FROM tools"))
            }
            rows = {
                (row.agent_id, row.name): (row.config, row.is_active, row.assignment_source)
                for row in connection.execute(
                    sa.text(
                        "SELECT at.agent_id, t.name, at.config, at.is_active, at.assignment_source "
                        "FROM agent_tools at JOIN tools t ON t.id = at.tool_id"
                    )
                )
            }
    finally:
        engine.dispose()

    assert tools["view_slides"] == (view_slides, "system", False)
    assert tools["view_file"][1:] == ("system", False)
    assert rows == {
        ("main", "view_file"): ({}, True, "system_default"),
        ("kb-agent", "view_file"): (_KB_MARKER, True, "system_default"),
        ("user-added", "view_file"): ({"require_approval": True}, True, "user"),
        ("user-removed", "view_file"): ({}, False, "user"),
        ("main", "read_attachment"): ({}, True, "system_default"),
    }


def test_an_existing_view_file_choice_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a view_file assignment that already exists is overwritten by the retired tool's row."""
    migration = importlib.import_module("agentflow_core.migrations.versions.0348_view_slides_to_view_file")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    view_slides, view_file = uuid.uuid4(), uuid.uuid4()
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE tools (id uuid PRIMARY KEY, name text UNIQUE NOT NULL, source text NOT NULL, "
                    "available boolean NOT NULL DEFAULT true) ON COMMIT DROP"
                )
            )
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE agent_tools (agent_id text NOT NULL, tool_id uuid NOT NULL "
                    "REFERENCES tools(id) ON DELETE CASCADE, config jsonb NOT NULL, is_active boolean NOT NULL, "
                    "assignment_source text NOT NULL, PRIMARY KEY (agent_id, tool_id)) ON COMMIT DROP"
                )
            )
            connection.execute(
                sa.text("INSERT INTO tools (id, name, source) VALUES (:id, :name, 'system')"),
                [{"id": view_slides, "name": "view_slides"}, {"id": view_file, "name": "view_file"}],
            )
            connection.execute(
                sa.text("INSERT INTO agent_tools VALUES (:agent, :tool, '{}'::jsonb, :active, 'user')"),
                [
                    {"agent": "custom", "tool": view_slides, "active": True},
                    {"agent": "custom", "tool": view_file, "active": False},
                ],
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            migration.upgrade()

            rows = connection.execute(
                sa.text("SELECT t.name, at.is_active FROM agent_tools at JOIN tools t ON t.id = at.tool_id")
            ).all()
    finally:
        engine.dispose()

    assert [tuple(row) for row in rows] == [("view_file", False)]
