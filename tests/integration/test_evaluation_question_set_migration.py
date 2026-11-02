from __future__ import annotations

import importlib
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


def test_question_set_migration_downgrade_preserves_deleted_run_snapshots(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0303_evaluation_question_sets"))
    database_url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(database_url)
    schema = f"test_eval_question_set_migration_{uuid4().hex}"

    with engine.begin() as connection:
        connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        try:
            connection.execute(sa.text(f'SET LOCAL search_path TO "{schema}"'))
            connection.execute(sa.text("CREATE TABLE evaluation_question_sets (id VARCHAR(255) PRIMARY KEY)"))
            connection.execute(
                sa.text("CREATE TABLE evaluation_runs (id VARCHAR(255) PRIMARY KEY, question_set_id VARCHAR(255))")
            )
            connection.execute(
                sa.text(
                    "ALTER TABLE evaluation_runs ADD CONSTRAINT fk_evaluation_runs_question_set "
                    "FOREIGN KEY (question_set_id) REFERENCES evaluation_question_sets(id) ON DELETE SET NULL"
                )
            )
            connection.execute(
                sa.text("CREATE INDEX idx_evaluation_runs_question_set ON evaluation_runs (question_set_id)")
            )
            connection.execute(sa.text("INSERT INTO evaluation_question_sets (id) VALUES ('set-deleted-later')"))
            connection.execute(
                sa.text("INSERT INTO evaluation_runs (id, question_set_id) VALUES ('legacy-run', 'set-deleted-later')")
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            migration._upgrade_evaluation_run_question_set_ids()
            connection.execute(
                sa.text(
                    "INSERT INTO evaluation_runs (id, question_set_ids) "
                    "VALUES ('new-run', '[\"set-deleted-later\"]'::jsonb)"
                )
            )
            connection.execute(sa.text("DELETE FROM evaluation_question_sets WHERE id = 'set-deleted-later'"))
            migration._downgrade_evaluation_run_question_set_ids()

            restored = dict(
                connection.execute(sa.text("SELECT id, question_set_id FROM evaluation_runs ORDER BY id")).all()
            )
            foreign_key = connection.execute(
                sa.text(
                    "SELECT conname, confdeltype FROM pg_constraint "
                    "WHERE conrelid = to_regclass(:table_name) AND contype = 'f'"
                ),
                {"table_name": f"{schema}.evaluation_runs"},
            ).all()
        finally:
            connection.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))

    engine.dispose()
    assert restored == {"legacy-run": None, "new-run": None}
    assert foreign_key == [("fk_evaluation_runs_question_set", "n")]
