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


def _run_migration(monkeypatch: pytest.MonkeyPatch, final_responses: list[str]) -> dict[str, str | None]:
    migration = importlib.import_module("migrations.versions.0256_backfill_evaluation_candidate_answers")
    engine = sa.create_engine(_sync_url())
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    """
                    CREATE TEMP TABLE evaluation_candidate_attempts (
                        id TEXT PRIMARY KEY,
                        conversation_id TEXT,
                        status TEXT NOT NULL,
                        candidate_answer TEXT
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
                        part_type TEXT NOT NULL,
                        content TEXT NOT NULL,
                        extra_metadata JSONB NOT NULL
                    ) ON COMMIT DROP
                    """
                )
            )
            connection.execute(
                sa.text(
                    """
                    INSERT INTO evaluation_candidate_attempts (id, conversation_id, status, candidate_answer)
                    VALUES
                        ('completed', 'candidate-conversation', 'completed', NULL),
                        ('preserved', 'preserved-conversation', 'completed', 'already saved'),
                        ('failed', NULL, 'failed', NULL)
                    """
                )
            )
            parts = [
                {
                    "id": f"part-{index}",
                    "conversation_id": "candidate-conversation",
                    "part_type": "agent_text",
                    "content": response,
                    "extra_metadata": json.dumps({"final_response": True, "trace_phase_name": "text_output"}),
                }
                for index, response in enumerate(final_responses)
            ]
            parts.extend(
                [
                    {
                        "id": "intermediate",
                        "conversation_id": "candidate-conversation",
                        "part_type": "agent_text",
                        "content": "not the final answer",
                        "extra_metadata": json.dumps({"final_response": False, "trace_phase_name": "analysis"}),
                    },
                    {
                        "id": "tool-response",
                        "conversation_id": "candidate-conversation",
                        "part_type": "tool_response",
                        "content": "tool output",
                        "extra_metadata": "{}",
                    },
                ]
            )
            connection.execute(
                sa.text(
                    """
                    INSERT INTO conversation_parts (id, conversation_id, part_type, content, extra_metadata)
                    VALUES (:id, :conversation_id, :part_type, :content, CAST(:extra_metadata AS JSONB))
                    """
                ),
                parts,
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration.upgrade()
            return dict(
                connection.execute(sa.text("SELECT id, candidate_answer FROM evaluation_candidate_attempts")).all()
            )
    finally:
        engine.dispose()


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required")
def test_upgrade_backfills_only_the_unique_final_candidate_response(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = _run_migration(monkeypatch, ["saved candidate answer"])

    assert answers == {
        "completed": "saved candidate answer",
        "preserved": "already saved",
        "failed": None,
    }


@pytest.mark.parametrize("final_responses", [[], ["first", "second"]])
@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required")
def test_upgrade_leaves_completed_attempt_without_one_final_response_unset(
    monkeypatch: pytest.MonkeyPatch,
    final_responses: list[str],
) -> None:
    answers = _run_migration(monkeypatch, final_responses)

    assert answers == {"completed": None, "preserved": "already saved", "failed": None}
