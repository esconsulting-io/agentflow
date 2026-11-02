from __future__ import annotations

import importlib
import json
import os
from uuid import uuid4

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


_CONSTRAINT_DEF_QUERY = """
    SELECT pg_get_constraintdef(oid)
    FROM pg_constraint
    WHERE conname = 'check_conversation_origin_type'
"""


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def test_upgrade_canonicalizes_legacy_agent_lab_lane_rows_and_constraint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = importlib.reload(
        importlib.import_module("migrations.versions.0203_collapse_legacy_agent_lab_lane_origin")
    )
    engine = sa.create_engine(_sync_url())
    prefix = f"migration-{uuid4().hex}"
    legacy_id = f"{prefix}-legacy-lane"
    old_migration_id = f"{prefix}-0113-lane"
    legacy_experiment_id = f"{prefix}-eval-attempt"
    session_id = f"{prefix}-session"
    chat_id = f"{prefix}-chat"

    with engine.begin() as connection:
        # 0203 rewrites the shared schema's origin-type constraint to its own
        # revision's vocabulary. Keep the definition this database actually has
        # so it can be put back before the transaction commits.
        head_constraint = connection.execute(sa.text(_CONSTRAINT_DEF_QUERY)).scalar_one()
        connection.execute(sa.text("ALTER TABLE conversations DROP CONSTRAINT check_conversation_origin_type"))
        connection.execute(
            sa.text(
                """
                INSERT INTO conversations (id, origin_type, extra_metadata, created_at, updated_at)
                VALUES
                    (
                        :legacy_id,
                        'agent_lab_lane',
                        '{"agent_lab_lane":{"session_id":"lab-parent","target":{"id":"old-target"}},"keep":"yes"}'::jsonb,
                        now(),
                        now()
                    ),
                    (
                        :old_migration_id,
                        'agent_lab',
                        '{"agent_lab_lane":{"session_id":"lab-parent","target":{"id":"old-target"}},"_agentflow_0113_legacy_origin_type":"agent_lab_lane"}'::jsonb,
                        now(),
                        now()
                    ),
                    (
                        :session_id,
                        'agent_lab',
                        CAST(:session_metadata AS JSONB),
                        now(),
                        now()
                    ),
                    (
                        :chat_id,
                        'user_chat',
                        '{"source":"unrelated"}'::jsonb,
                        now(),
                        now()
                    )
                """
            ),
            {
                "legacy_id": legacy_id,
                "old_migration_id": old_migration_id,
                "session_id": session_id,
                "chat_id": chat_id,
                "session_metadata": json.dumps(
                    {"agent_lab": {"targets": [{"id": "old-target", "tool_count": 3}], "lanes": []}}
                ),
            },
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        migration.upgrade()

        origins = dict(
            connection.execute(
                sa.text("SELECT id, origin_type FROM conversations WHERE id LIKE :prefix || '%'"),
                {"prefix": prefix},
            ).all()
        )
        metadata = dict(
            connection.execute(
                sa.text("SELECT id, extra_metadata FROM conversations WHERE id LIKE :prefix || '%'"),
                {"prefix": prefix},
            ).all()
        )
        constraint = connection.execute(sa.text(_CONSTRAINT_DEF_QUERY)).scalar_one()
        connection.execute(
            sa.text("DELETE FROM conversations WHERE id LIKE :prefix || '%'"),
            {"prefix": prefix},
        )
        connection.execute(sa.text("ALTER TABLE conversations DROP CONSTRAINT check_conversation_origin_type"))
        connection.execute(
            sa.text(f"ALTER TABLE conversations ADD CONSTRAINT check_conversation_origin_type {head_constraint}")
        )

        eval_origin_migration = importlib.import_module("migrations.versions.0240_eval_attempt_origin")
        monkeypatch.setattr(eval_origin_migration, "op", Operations(MigrationContext.configure(connection)))
        eval_origin_migration.upgrade()
        connection.execute(
            sa.text(
                """
                INSERT INTO conversations (id, origin_type, extra_metadata, created_at, updated_at)
                VALUES (:conversation_id, 'eval_attempt', '{"surface":"internal_eval"}'::jsonb, now(), now())
                """
            ),
            {"conversation_id": legacy_experiment_id},
        )
        experiment_migration = importlib.import_module("migrations.versions.0241_experiment_origin")
        monkeypatch.setattr(experiment_migration, "op", Operations(MigrationContext.configure(connection)))
        experiment_migration.upgrade()
        migrated_origin = connection.execute(
            sa.text("SELECT origin_type FROM conversations WHERE id = :conversation_id"),
            {"conversation_id": legacy_experiment_id},
        ).scalar_one()
        constraint = connection.execute(
            sa.text(
                """
                SELECT pg_get_constraintdef(oid)
                FROM pg_constraint
                WHERE conname = 'check_conversation_origin_type'
                """
            )
        ).scalar_one()

    engine.dispose()

    assert origins == {
        legacy_id: "agent_lab",
        old_migration_id: "agent_lab",
        session_id: "agent_lab",
        chat_id: "user_chat",
    }
    assert metadata[legacy_id] == {
        "agent_lab": {"record_type": "lane", "session_id": "lab-parent", "target": {"id": "old-target"}},
        "keep": "yes",
    }
    assert metadata[old_migration_id] == {
        "agent_lab": {"record_type": "lane", "session_id": "lab-parent", "target": {"id": "old-target"}}
    }
    assert metadata[session_id] == {
        "agent_lab": {
            "record_type": "session",
            "targets": [{"id": "old-target"}],
            "lanes": [],
        }
    }
    assert "agent_lab_lane" not in constraint
    assert migrated_origin == "experiment"
    assert "experiment" in constraint
    assert "eval_attempt" not in constraint


def test_downgrade_fails_closed_for_lossy_metadata_rewrite() -> None:
    migration = importlib.reload(
        importlib.import_module("migrations.versions.0203_collapse_legacy_agent_lab_lane_origin")
    )

    with pytest.raises(RuntimeError, match="cannot be downgraded"):
        migration.downgrade()


def test_upgrade_rejects_malformed_legacy_lane_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(
        importlib.import_module("migrations.versions.0203_collapse_legacy_agent_lab_lane_origin")
    )
    engine = sa.create_engine(_sync_url())
    conversation_id = f"migration-{uuid4().hex}-malformed"

    with pytest.raises(RuntimeError, match="malformed legacy Agent Lab lane"), engine.begin() as connection:
        connection.execute(sa.text("ALTER TABLE conversations DROP CONSTRAINT check_conversation_origin_type"))
        connection.execute(
            sa.text(
                """
                INSERT INTO conversations (id, origin_type, extra_metadata, created_at, updated_at)
                VALUES (:conversation_id, 'agent_lab_lane', '{"agent_lab_lane":{"target":{}}}'::jsonb, now(), now())
                """
            ),
            {"conversation_id": conversation_id},
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()

    engine.dispose()
