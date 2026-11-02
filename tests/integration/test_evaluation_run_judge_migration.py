from __future__ import annotations

import importlib
import os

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


def test_upgrade_records_a_judge_for_every_run_including_runs_that_predate_judge_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the upgrade refuses, or leaves without a judge, the runs created before judge attempts existed."""
    migration = importlib.import_module("migrations.versions.0306_evaluation_judges")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            for table in (
                "evaluation_runs (id TEXT PRIMARY KEY)",
                "evaluation_questions (id TEXT PRIMARY KEY, run_id TEXT NOT NULL)",
                "evaluation_candidate_attempts (id TEXT PRIMARY KEY, question_id TEXT NOT NULL)",
                "evaluation_judge_attempts (id TEXT PRIMARY KEY, candidate_attempt_id TEXT NOT NULL, "
                "model_id TEXT NOT NULL, created_at TIMESTAMP NOT NULL)",
            ):
                connection.execute(sa.text(f"CREATE TEMP TABLE {table} ON COMMIT DROP"))
            connection.execute(
                sa.text(
                    """
                    INSERT INTO evaluation_runs (id) VALUES ('judged'), ('pre-judge');
                    INSERT INTO evaluation_questions (id, run_id) VALUES ('q-judged', 'judged'), ('q-pre', 'pre-judge');
                    INSERT INTO evaluation_candidate_attempts (id, question_id)
                    VALUES ('a-judged', 'q-judged'), ('a-pre', 'q-pre');
                    INSERT INTO evaluation_judge_attempts (id, candidate_attempt_id, model_id, created_at) VALUES
                        ('j-first', 'a-judged', 'openai/gpt-5.4-nano', '2026-09-20 10:00'),
                        ('j-later', 'a-judged', 'openai/gpt-5.4', '2026-09-20 11:00');
                    """
                )
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration._upgrade_evaluation_run_judge()
            judges = {
                row.id: (row.judge_model_id, row.judge_reasoning)
                for row in connection.execute(
                    sa.text("SELECT id, judge_model_id, judge_reasoning FROM evaluation_runs")
                )
            }
    finally:
        engine.dispose()

    assert judges == {
        "judged": ("openai/gpt-5.4-nano", {"mode": "omitted"}),
        "pre-judge": (migration._evaluation_run_judge_JUDGE_AGENT_MODEL_ID, {"mode": "omitted"}),
    }
