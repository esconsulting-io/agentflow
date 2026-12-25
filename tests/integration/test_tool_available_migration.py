"""Tool ``is_active`` rows split into the ``available`` switch and the ``archived_at`` deletion marker."""

from __future__ import annotations

import datetime as dt
import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]

UPDATED_AT = dt.datetime(2026, 11, 5, 20, 48, 58)


def test_upgrade_splits_every_inactive_row_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.import_module("agentflow_core.migrations.versions.0329_tool_available")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    rows = {
        "active": (True, {}, None, "custom"),
        "switched_off": (False, {"inactive_reason": "global_disabled"}, None, "custom"),
        "deleted": (False, {"inactive_reason": "deleted"}, None, "custom"),
        "inactive_without_reason": (False, {}, None, "system"),
        "removed_from_code": (False, {}, {"disabled_reason": "removed_from_code", "icon": "bolt"}, "system"),
    }

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE tools (name text PRIMARY KEY, is_active boolean NOT NULL, "
                    "extra_metadata jsonb NOT NULL, configuration jsonb, source text NOT NULL, "
                    "updated_at timestamp NOT NULL) ON COMMIT DROP"
                )
            )
            connection.execute(sa.text("CREATE INDEX idx_tools_is_active ON tools (is_active)"))
            connection.execute(
                sa.text(
                    "INSERT INTO tools VALUES (:name, :active, CAST(:extra AS jsonb), CAST(:config AS jsonb), "
                    ":source, :updated_at)"
                ),
                [
                    {
                        "name": name,
                        "active": active,
                        "extra": json.dumps(extra),
                        "config": None if config is None else json.dumps(config),
                        "source": source,
                        "updated_at": UPDATED_AT,
                    }
                    for name, (active, extra, config, source) in rows.items()
                ],
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            migration.upgrade()

            result = {
                name: (available, archived_at, extra, config)
                for name, available, archived_at, extra, config in connection.execute(
                    sa.text("SELECT name, available, archived_at, extra_metadata, configuration FROM tools")
                )
            }
            assert result == {
                "active": (True, None, {}, None),
                "switched_off": (False, None, {}, None),
                "deleted": (True, UPDATED_AT, {}, None),
                "inactive_without_reason": (True, UPDATED_AT, {}, None),
                "removed_from_code": (True, UPDATED_AT, {}, {"icon": "bolt"}),
            }
    finally:
        engine.dispose()
