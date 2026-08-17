"""PostgreSQL proof for retiring and restoring the scheduled_wakeups table."""

from __future__ import annotations

import importlib
import os
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def test_drop_scheduled_wakeups_round_trip_restores_the_postgres_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0167_drop_scheduled_wakeups"))
    engine = sa.create_engine(_sync_url())
    schema = f"test_drop_scheduled_wakeups_{uuid4().hex}"

    with engine.begin() as connection:
        connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        try:
            connection.execute(sa.text(f'SET LOCAL search_path TO "{schema}"'))
            connection.execute(sa.text("CREATE TABLE conversations (id VARCHAR(255) PRIMARY KEY)"))
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            migration.downgrade()
            migration.upgrade()
            assert sa.inspect(connection).has_table("scheduled_wakeups", schema=schema) is False
            migration.downgrade()

            inspector = sa.inspect(connection)
            columns = {column["name"]: column for column in inspector.get_columns("scheduled_wakeups", schema=schema)}
            assert set(columns) == {
                "id",
                "conversation_id",
                "tool_call_id",
                "note",
                "scheduled_seconds",
                "run_at",
                "status",
                "attempts",
                "max_attempts",
                "claimed_at",
                "completed_at",
                "last_error",
                "created_at",
                "updated_at",
                "funding_policy",
                "principal_snapshot",
            }
            assert {name for name, column in columns.items() if column["nullable"]} == {
                "claimed_at",
                "completed_at",
                "last_error",
                "principal_snapshot",
            }
            assert inspector.get_pk_constraint("scheduled_wakeups", schema=schema)["constrained_columns"] == ["id"]
            assert {
                constraint["name"] for constraint in inspector.get_check_constraints("scheduled_wakeups", schema=schema)
            } == {
                "check_scheduled_wakeups_status",
                "check_scheduled_wakeups_scheduled_seconds_positive",
                "check_scheduled_wakeups_attempts_non_negative",
                "check_scheduled_wakeups_max_attempts_positive",
                "ck_scheduled_wakeups_funding_principal",
            }
            foreign_keys = inspector.get_foreign_keys("scheduled_wakeups", schema=schema)
            assert len(foreign_keys) == 1
            assert foreign_keys[0]["name"] == "fk_scheduled_wakeups_conversation"
            assert foreign_keys[0]["constrained_columns"] == ["conversation_id"]
            assert foreign_keys[0]["referred_table"] == "conversations"
            assert foreign_keys[0]["referred_columns"] == ["id"]
            assert foreign_keys[0]["options"] == {"ondelete": "CASCADE"}
            assert {index["name"] for index in inspector.get_indexes("scheduled_wakeups", schema=schema)} == {
                "idx_scheduled_wakeups_conversation",
                "idx_scheduled_wakeups_due",
                "idx_scheduled_wakeups_processing_claimed",
            }

            connection.execute(sa.text("INSERT INTO conversations (id) VALUES ('conv-1')"))
            connection.execute(
                sa.text(
                    "INSERT INTO scheduled_wakeups "
                    "(id, conversation_id, tool_call_id, note, scheduled_seconds, run_at) "
                    "VALUES ('wake-system', 'conv-1', 'call-1', 'resume', 60, NOW())"
                )
            )
            defaulted = (
                connection.execute(
                    sa.text(
                        "SELECT status, attempts, max_attempts, funding_policy, principal_snapshot, "
                        "created_at IS NOT NULL AS has_created_at, "
                        "updated_at IS NOT NULL AS has_updated_at "
                        "FROM scheduled_wakeups WHERE id = 'wake-system'"
                    )
                )
                .mappings()
                .one()
            )
            assert dict(defaulted) == {
                "status": "scheduled",
                "attempts": 0,
                "max_attempts": 5,
                "funding_policy": "system",
                "principal_snapshot": None,
                "has_created_at": True,
                "has_updated_at": True,
            }

            with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
                connection.execute(
                    sa.text(
                        "INSERT INTO scheduled_wakeups "
                        "(id, conversation_id, tool_call_id, note, scheduled_seconds, run_at, funding_policy) "
                        "VALUES ('invalid-principal', 'conv-1', 'call-2', 'resume', 60, NOW(), 'principal')"
                    )
                )

            connection.execute(
                sa.text(
                    "INSERT INTO scheduled_wakeups "
                    "(id, conversation_id, tool_call_id, note, scheduled_seconds, run_at, "
                    "funding_policy, principal_snapshot) "
                    "VALUES ('wake-principal', 'conv-1', 'call-3', 'resume', 60, NOW(), "
                    "'principal', '{\"subject\": \"user-1\"}'::jsonb)"
                )
            )
            connection.execute(sa.text("DELETE FROM conversations WHERE id = 'conv-1'"))
            assert connection.execute(sa.text("SELECT COUNT(*) FROM scheduled_wakeups")).scalar_one() == 0
        finally:
            connection.execute(sa.text("SET LOCAL search_path TO public"))
            connection.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))

    engine.dispose()
