"""Migration 0335 renames the prompt-block switch to ``available`` in the column and the revert payload, reversibly."""

from __future__ import annotations

import json
import os
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

from tests.fixtures.session_database import record_provisioned_database

pytestmark = [pytest.mark.integration, pytest.mark.database]

_BEFORE = "0334_teams_thread_indexes"
_REVISION = "0335_prompt_block_available"
# name -> (switch value, ``previous`` revert payload as stored before the migration)
_ROWS: dict[str, tuple[bool, dict[str, object] | None]] = {
    "on-with-previous": (True, {"body": "Earlier body.", "enabled": False}),
    "off-with-previous": (False, {"body": "Earlier body.", "enabled": True}),
    "on-without-previous": (True, None),
    "off-previous-without-switch": (False, {"body": "Earlier body."}),
}


def _columns(connection: sa.Connection) -> set[str]:
    return set(
        connection.execute(
            sa.text("SELECT column_name FROM information_schema.columns WHERE table_name = 'prompt_blocks'")
        ).scalars()
    )


def _indexes(connection: sa.Connection) -> set[str]:
    return set(
        connection.execute(sa.text("SELECT indexname FROM pg_indexes WHERE tablename = 'prompt_blocks'")).scalars()
    )


def _rows(connection: sa.Connection, column: str) -> dict[str, tuple[bool, dict[str, object] | None]]:
    return {
        row.name: (row.switch, row.previous)
        for row in connection.execute(
            sa.text(f"SELECT name, {column} AS switch, previous FROM prompt_blocks WHERE name = ANY(:names)"),
            {"names": list(_ROWS)},
        )
    }


def _renamed(previous: dict[str, object] | None, old: str, new: str) -> dict[str, object] | None:
    if previous is None or old not in previous:
        return previous
    return {(new if key == old else key): value for key, value in previous.items()}


def test_upgrade_and_downgrade_preserve_switch_and_revert_payload() -> None:
    admin_url = sa.make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg")
    name = f"prompt_available_migration_{uuid4().hex}"
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    engine = sa.create_engine(admin_url.set(database=name))
    config = Config("alembic.ini")
    config.attributes["database_url"] = admin_url.set(database=name).render_as_string(hide_password=False)
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        record_provisioned_database(name)
        command.upgrade(config, _BEFORE)
        with engine.begin() as connection:
            for block_name, (switch, previous) in _ROWS.items():
                connection.execute(
                    sa.text(
                        "INSERT INTO prompt_blocks (id, name, body, enabled, previous, created_at, updated_at) "
                        "VALUES (:id, :name, 'Body.', :switch, CAST(:previous AS jsonb), now(), now())"
                    ),
                    {
                        "id": uuid4(),
                        "name": block_name,
                        "switch": switch,
                        "previous": None if previous is None else json.dumps(previous),
                    },
                )

        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            assert "enabled" not in _columns(connection)
            assert "idx_prompt_blocks_available_active" in _indexes(connection)
            assert "idx_prompt_blocks_enabled_active" not in _indexes(connection)
            assert _rows(connection, "available") == {
                block_name: (switch, _renamed(previous, "enabled", "available"))
                for block_name, (switch, previous) in _ROWS.items()
            }

        command.downgrade(config, _BEFORE)
        with engine.connect() as connection:
            assert "available" not in _columns(connection)
            assert "idx_prompt_blocks_enabled_active" in _indexes(connection)
            assert _rows(connection, "enabled") == _ROWS

        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert _rows(connection, "available")["off-with-previous"] == (
                False,
                {"body": "Earlier body.", "available": True},
            )
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()
