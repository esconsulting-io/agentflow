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


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required")
def test_upgrade_embeds_candidate_conversations_and_renames_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = importlib.import_module("migrations.versions.0300_agent_lab_candidate_response_contract")
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                """
                CREATE TEMP TABLE conversations (
                    id TEXT PRIMARY KEY,
                    origin_type TEXT NOT NULL,
                    extra_metadata JSONB NOT NULL
                ) ON COMMIT DROP
                """
            )
        )
        connection.execute(
            sa.text(
                """
                CREATE TEMP TABLE conversation_parts (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    extra_metadata JSONB NOT NULL
                ) ON COMMIT DROP
                """
            )
        )
        connection.execute(
            sa.text(
                """
                INSERT INTO conversations (id, origin_type, extra_metadata)
                VALUES
                    (
                        'experiment',
                        'agent_lab',
                        CAST(:experiment AS JSONB)
                    ),
                    (
                        'candidate-main',
                        'agent_lab',
                        CAST(:candidate AS JSONB)
                    ),
                    (
                        'candidate-research',
                        'agent_lab',
                        CAST(:candidate_research AS JSONB)
                    ),
                    (
                        'unrelated',
                        'user_chat',
                        '{"keep": true}'::JSONB
                    )
                """
            ),
            {
                "experiment": json.dumps(
                    {
                        "agent_lab": {
                            "record_type": "session",
                            "candidates": [
                                {"id": "main", "agent_id": "agent-main"},
                                {"id": "research", "agent_id": "agent-research"},
                            ],
                            "lanes": [
                                {"candidate_id": "main", "conversation_id": "candidate-main"},
                                {"candidate_id": "research", "conversation_id": "candidate-research"},
                            ],
                            "auto": {"mode": "manual"},
                        }
                    }
                ),
                "candidate": json.dumps(
                    {
                        "agent_lab": {
                            "record_type": "lane",
                            "session_id": "experiment",
                            "candidate": {"id": "main", "agent_id": "agent-main"},
                            "unrelated": "preserved",
                        }
                    }
                ),
                "candidate_research": json.dumps(
                    {
                        "agent_lab": {
                            "record_type": "lane",
                            "session_id": "experiment",
                            "candidate": {"id": "research", "agent_id": "agent-research"},
                        }
                    }
                ),
            },
        )
        connection.execute(
            sa.text(
                """
                INSERT INTO conversation_parts (id, conversation_id, extra_metadata)
                VALUES ('message', 'experiment', CAST(:metadata AS JSONB))
                """
            ),
            {
                "metadata": json.dumps(
                    {
                        "agent_lab_event": "message",
                        "message_id": "message",
                        "lanes": [
                            {
                                "candidate_id": "main",
                                "conversation_id": "candidate-main",
                                "message_id": "message-main",
                            },
                            {
                                "candidate_id": "research",
                                "conversation_id": "candidate-research",
                                "message_id": "message-research",
                            },
                        ],
                    }
                )
            },
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()

        experiment = connection.execute(
            sa.text("SELECT extra_metadata FROM conversations WHERE id = 'experiment'")
        ).scalar_one()
        candidate = connection.execute(
            sa.text("SELECT extra_metadata FROM conversations WHERE id = 'candidate-main'")
        ).scalar_one()
        message = connection.execute(
            sa.text("SELECT extra_metadata FROM conversation_parts WHERE id = 'message'")
        ).scalar_one()

    engine.dispose()

    assert "record_type" not in experiment["agent_lab"]
    assert "lanes" not in experiment["agent_lab"]
    assert [item["conversation_id"] for item in experiment["agent_lab"]["candidates"]] == [
        "candidate-main",
        "candidate-research",
    ]
    assert candidate["agent_lab"] == {
        "unrelated": "preserved",
        "experiment_id": "experiment",
        "candidate_id": "main",
    }
    assert message["responses"] == [
        {"candidate_id": "main", "message_id": "message-main"},
        {"candidate_id": "research", "message_id": "message-research"},
    ]
    assert "lanes" not in message


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required")
def test_upgrade_carries_legacy_target_sessions_into_the_candidate_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-candidate sessions (targets/target_id/approved_target_id/target) migrate instead of blocking the upgrade."""
    migration = importlib.import_module("migrations.versions.0300_agent_lab_candidate_response_contract")
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "CREATE TEMP TABLE conversations (id TEXT PRIMARY KEY, origin_type TEXT NOT NULL, "
                "extra_metadata JSONB NOT NULL) ON COMMIT DROP"
            )
        )
        connection.execute(
            sa.text(
                "CREATE TEMP TABLE conversation_parts (id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, "
                "extra_metadata JSONB NOT NULL) ON COMMIT DROP"
            )
        )
        connection.execute(
            sa.text(
                """
                INSERT INTO conversations (id, origin_type, extra_metadata) VALUES
                    ('legacy', 'agent_lab', CAST(:session AS JSONB)),
                    ('legacy-lane', 'agent_lab', CAST(:lane AS JSONB))
                """
            ),
            {
                "session": json.dumps(
                    {
                        "agent_lab": {
                            "record_type": "session",
                            "targets": [{"id": "main", "agent_id": "agent-main"}],
                            "lanes": [{"target_id": "main", "conversation_id": "legacy-lane"}],
                            "auto": {
                                "mode": "manual",
                                "proposals": [{"status": "approved", "approved_target_id": "main"}],
                            },
                        }
                    }
                ),
                "lane": json.dumps(
                    {
                        "agent_lab": {
                            "record_type": "lane",
                            "session_id": "legacy",
                            "target": {"id": "main", "agent_id": "agent-main"},
                        }
                    }
                ),
            },
        )
        connection.execute(
            sa.text(
                "INSERT INTO conversation_parts (id, conversation_id, extra_metadata) "
                "VALUES ('legacy-message', 'legacy', CAST(:metadata AS JSONB))"
            ),
            {
                "metadata": json.dumps(
                    {
                        "agent_lab_event": "message",
                        "message_id": "legacy-message",
                        "lanes": [{"target_id": "main", "conversation_id": "legacy-lane", "message_id": "m-1"}],
                    }
                )
            },
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()

        session = connection.execute(
            sa.text("SELECT extra_metadata FROM conversations WHERE id = 'legacy'")
        ).scalar_one()
        message = connection.execute(
            sa.text("SELECT extra_metadata FROM conversation_parts WHERE id = 'legacy-message'")
        ).scalar_one()

    engine.dispose()

    payload = session["agent_lab"]
    assert "targets" not in payload
    assert [candidate["id"] for candidate in payload["candidates"]] == ["main"]
    assert payload["candidates"][0]["conversation_id"] == "legacy-lane"
    assert payload["auto"]["proposals"] == [{"status": "approved", "approved_candidate_id": "main"}]
    assert message["responses"] == [{"candidate_id": "main", "message_id": "m-1"}]
