"""Migration 0340 fills missing conversation origins from run evidence and makes ``origin_type`` required."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
import pytest
import sqlalchemy as sa

from tests.fixtures.session_database import record_provisioned_database

pytestmark = [pytest.mark.integration, pytest.mark.database]

_REVISION = "0340_conversation_origin_type_required"
_STARTED = datetime(2026, 11, 1, 12, 0, 0)
# conversation id -> (stored origin_type, run metadata origin_type values in start order)
_CONVERSATIONS: dict[str, tuple[str | None, tuple[str, ...]]] = {
    "earliest-run-origin": (None, ("system_chat", "user_chat")),
    "unrecognized-run-origin": (None, ("agent_run",)),
    "run-without-origin": (None, ("",)),
    "no-runs": (None, ()),
    "stored-origin": ("workflow_chat", ("system_chat",)),
}
_EXPECTED = {
    "earliest-run-origin": "system_chat",
    "unrecognized-run-origin": "user_chat",
    "run-without-origin": "user_chat",
    "no-runs": "user_chat",
    "stored-origin": "workflow_chat",
}


def _origins(connection: sa.Connection) -> dict[str, str | None]:
    return {
        row.id: row.origin_type
        for row in connection.execute(
            sa.text("SELECT id, origin_type FROM conversations WHERE id = ANY(:ids)"), {"ids": list(_CONVERSATIONS)}
        )
    }


def _origin_nullable(connection: sa.Connection) -> bool:
    return (
        connection.execute(
            sa.text(
                "SELECT is_nullable FROM information_schema.columns "
                "WHERE table_name = 'conversations' AND column_name = 'origin_type'"
            )
        ).scalar_one()
        == "YES"
    )


def test_upgrade_backfills_from_earliest_run_and_requires_origin() -> None:
    admin_url = sa.make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg")
    name = f"conversation_origin_required_{uuid4().hex}"
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    engine = sa.create_engine(admin_url.set(database=name))
    config = Config("alembic.ini")
    config.attributes["database_url"] = admin_url.set(database=name).render_as_string(hide_password=False)
    before = ScriptDirectory.from_config(config).get_revision(_REVISION).down_revision
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        record_provisioned_database(name)
        command.upgrade(config, before)
        with engine.begin() as connection:
            for conversation_id, (origin_type, run_origins) in _CONVERSATIONS.items():
                connection.execute(
                    sa.text("INSERT INTO conversations (id, title, origin_type) VALUES (:id, 'Conversation', :origin)"),
                    {"id": conversation_id, "origin": origin_type},
                )
                for offset, run_origin in enumerate(run_origins):
                    metadata = {"origin_type": run_origin} if run_origin else {}
                    connection.execute(
                        sa.text(
                            "INSERT INTO conversation_runs (id, conversation_id, started_at, extra_metadata) "
                            "VALUES (:id, :conversation_id, :started_at, CAST(:metadata AS jsonb))"
                        ),
                        {
                            "id": f"run-{conversation_id}-{offset}",
                            "conversation_id": conversation_id,
                            "started_at": _STARTED + timedelta(minutes=offset),
                            "metadata": json.dumps(metadata),
                        },
                    )

        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            assert _origins(connection) == _EXPECTED
            assert not _origin_nullable(connection)
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(sa.text("INSERT INTO conversations (id, title) VALUES ('missing-origin', 'Missing')"))

        command.downgrade(config, before)
        with engine.begin() as connection:
            assert _origin_nullable(connection)
            assert _origins(connection) == _EXPECTED
            connection.execute(sa.text("INSERT INTO conversations (id, title) VALUES ('missing-origin', 'Missing')"))
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()
