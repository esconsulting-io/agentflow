from __future__ import annotations

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url
from framework.guardrails.review import guardrail_review_from_run_metadata

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

_VERDICT = {
    "status": "blocked",
    "stage": "prompt",
    "execution_mode": "background",
    "guardrail_ids": ["pii_detection"],
    "latency_ms": 40,
    "evaluated_at": "2026-11-01T10:00:00",
    "state": 1,
    "label": "Sensitive material",
    "evidence": "API key in prompt",
    "triggered_guardrail_ids": ["pii_detection"],
}
_SETTLEMENT = {
    "status": "superseded",
    "guardrail_ids": ["pii_detection"],
    "latency_ms": 42,
    "evaluated_at": "2026-11-01T10:00:01",
    "state": 1,
    "label": "Sensitive material",
    "triggered_guardrail_ids": ["pii_detection"],
}
_RESPONSE = {"status": "flagged", "stage": "response", "execution_mode": "background", "state": 1}


def _migration():
    return importlib.import_module("migrations.versions.0361_guardrail_settlement_into_evaluations")


def _engine() -> sa.Engine:
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string
    return sa.create_engine(url.replace("+asyncpg", "+psycopg"))


def _seed(connection: sa.Connection, rows: dict[str, dict]) -> None:
    connection.execute(
        sa.text(
            "CREATE TEMP TABLE conversation_runs (id TEXT PRIMARY KEY, extra_metadata JSONB NOT NULL) ON COMMIT DROP"
        )
    )
    for run_id, metadata in rows.items():
        connection.execute(
            sa.text("INSERT INTO conversation_runs (id, extra_metadata) VALUES (:id, CAST(:metadata AS JSONB))"),
            {"id": run_id, "metadata": json.dumps(metadata)},
        )


def _metadata(connection: sa.Connection) -> dict[str, dict]:
    return {
        row.id: row.extra_metadata
        for row in connection.execute(sa.text("SELECT id, extra_metadata FROM conversation_runs"))
    }


def test_upgrade_moves_settlement_into_the_prompt_background_record_and_review_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = _migration()
    rows = {
        "verdict-and-settlement": {
            "keep": True,
            "guardrails": {
                "evaluations": {"prompt:background": _VERDICT, "response:background": _RESPONSE},
                "evaluation": _SETTLEMENT,
            },
        },
        "settlement-only": {"guardrails": {"evaluation": _SETTLEMENT}},
        "verdict-only": {"guardrails": {"evaluations": {"prompt:background": _VERDICT}}},
        "no-guardrails": {"other": 1},
    }
    engine = sa.create_engine(
        parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    )
    with engine.begin() as connection:
        _seed(connection, rows)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        upgraded = _metadata(connection)
    engine.dispose()

    merged = {**_VERDICT, **_SETTLEMENT}
    assert upgraded["verdict-and-settlement"] == {
        "keep": True,
        "guardrails": {"evaluations": {"prompt:background": merged, "response:background": _RESPONSE}},
    }
    assert upgraded["settlement-only"] == {"guardrails": {"evaluations": {"prompt:background": _SETTLEMENT}}}
    assert upgraded["verdict-only"] == rows["verdict-only"]
    assert upgraded["no-guardrails"] == rows["no-guardrails"]
    review = guardrail_review_from_run_metadata(upgraded["verdict-and-settlement"])
    assert review is not None
    assert review["status"] == "superseded"
    assert guardrail_review_from_run_metadata(upgraded["settlement-only"])["status"] == "superseded"


def test_downgrade_restores_the_settlement_record(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration()
    merged = {**_VERDICT, **_SETTLEMENT}
    rows = {
        "settled": {"guardrails": {"evaluations": {"prompt:background": merged}}},
        "allowed": {"guardrails": {"evaluations": {"prompt:background": {"status": "allowed", "state": 0}}}},
        "no-guardrails": {},
    }
    engine = sa.create_engine(
        parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    )
    with engine.begin() as connection:
        _seed(connection, rows)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.downgrade()
        downgraded = _metadata(connection)
    engine.dispose()

    assert downgraded["settled"] == {"guardrails": {"evaluations": {"prompt:background": merged}, "evaluation": merged}}
    assert downgraded["allowed"] == rows["allowed"]
    assert downgraded["no-guardrails"] == {}
