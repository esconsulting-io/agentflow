"""Upgrade supports proposal variants; rollback refuses to discard their durable settings."""

import importlib
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("populated", [False, True])
def test_lab_migration_round_trip_or_refusal_preserves_records(monkeypatch, populated):
    migration = importlib.import_module("agentflow_core.migrations.versions.0307_evaluation_lab_configurations")
    engine = sa.create_engine(
        parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    )
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TEMP TABLE evaluation_runs (id TEXT PRIMARY KEY) ON COMMIT DROP"))
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE evaluation_candidate_attempts (question_id TEXT, candidate_position INT, "
                    "model_id TEXT, reasoning JSONB, attempt_number INT, "
                    "CONSTRAINT uq_evaluation_candidate_attempt_model_reasoning_number "
                    "UNIQUE(question_id, model_id, reasoning, attempt_number)) ON COMMIT DROP"
                )
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration._upgrade_evaluation_lab_configurations()
            if populated:
                connection.execute(
                    sa.text(
                        "INSERT INTO evaluation_runs (id, source_evaluation) VALUES ('run', '{\"session_id\":\"lab\"}')"
                    )
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO evaluation_candidate_attempts VALUES "
                        "('q',0,'same','{}',1,jsonb_build_object('max_tokens',4096),'A'), "
                        "('q',1,'same','{}',1,jsonb_build_object('max_tokens',8192),'B')"
                    )
                )
                with pytest.raises(RuntimeError, match="must be preserved"):
                    migration._downgrade_evaluation_lab_configurations()
                assert (
                    connection.execute(
                        sa.text(
                            "SELECT count(*) FROM evaluation_candidate_attempts WHERE request_overrides IS NOT NULL"
                        )
                    ).scalar_one()
                    == 2
                )
            else:
                migration._downgrade_evaluation_lab_configurations()
                columns = (
                    connection.execute(
                        sa.text(
                            "SELECT attname FROM pg_attribute "
                            "WHERE attrelid='pg_temp.evaluation_runs'::regclass AND attnum>0 AND NOT attisdropped"
                        )
                    )
                    .scalars()
                    .all()
                )
                assert columns == ["id"]
    finally:
        engine.dispose()
