from __future__ import annotations

import importlib
import os
from unittest.mock import AsyncMock
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.endpoints import agent_lab_evaluations, evals
from framework.database.connection import get_current_tenant, get_database, parse_database_url
from framework.database.migration_models import (
    Conversation,
    EvaluationCandidateAttempt,
    EvaluationQuestion,
    EvaluationRun,
)
from tests.fixtures.principals import authenticated_principal_fixture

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


async def test_historical_references_survive_turn_migration_and_read_but_cannot_fund_new_work(
    processing_tenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep known NULL distinct from already-empty history; neither is a new executable reference."""
    db = await get_database()
    engine = sa.create_engine(db.engine.url.set(drivername="postgresql+psycopg"))
    migration = importlib.import_module("migrations.versions.0306_evaluation_judges")
    try:
        with engine.begin() as connection:
            for table in (
                "evaluation_question_set_items (id TEXT, question TEXT, expected_answer TEXT NOT NULL)",
                "evaluation_questions (id TEXT, question TEXT, expected_answer TEXT)",
                "evaluation_candidate_attempts (id TEXT)",
                "evaluation_judge_attempts (id TEXT, verdict JSONB)",
            ):
                connection.execute(sa.text(f"CREATE TEMP TABLE {table} ON COMMIT DROP"))
            connection.execute(
                sa.text(
                    "INSERT INTO evaluation_questions VALUES ('absent','Old question?',NULL),"
                    "('empty','Converted question?',''),('known','Answered question?','Supplied reference')"
                )
            )
            connection.execute(
                sa.text(
                    "INSERT INTO evaluation_question_set_items "
                    "VALUES ('known','Answered question?','Supplied reference')"
                )
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration._upgrade_evaluation_question_turns()
            migrated = {
                row.id: row.turns for row in connection.execute(sa.text("SELECT id,turns FROM evaluation_questions"))
            }
            assert {
                row.id: row.turns
                for row in connection.execute(sa.text("SELECT id,turns FROM evaluation_question_set_items"))
            } == {"known": migrated["known"]}
            assert [migrated[key][0]["expected_answer"] for key in ("absent", "empty", "known")] == [
                None,
                "",
                "Supplied reference",
            ]
    finally:
        engine.dispose()

    principal = authenticated_principal_fixture(
        user_id=f"historical-{uuid4().hex}",
        tenant_name=get_current_tenant(),
        token_scopes=("agentflow:admin",),
    )
    run_id, conversation_id, attempt_id = (f"history-{uuid4().hex}" for _ in range(3))
    async with db.async_session_factory() as session, session.begin():
        session.add(
            EvaluationRun(
                id=run_id,
                owner_user_id=principal.user_id,
                status="completed",
                question_set_ids=["historical-set"],
                judge_model_id="openai/gpt-5.4-mini",
                judge_reasoning={"mode": "omitted"},
            )
        )
        session.add(
            Conversation(
                id=conversation_id, origin_type="user_chat", owner_user_id=principal.user_id, extra_metadata={}
            )
        )
        await session.flush()
        questions = [
            EvaluationQuestion(
                id=f"{run_id}-{key}",
                run_id=run_id,
                position=index,
                turns=migrated[key],
                tool_mocks=[],
            )
            for index, key in enumerate(("absent", "empty", "known"))
        ]
        session.add_all(questions)
        await session.flush()
        session.add(
            EvaluationCandidateAttempt(
                id=attempt_id,
                question_id=questions[0].id,
                agent_id="historical-agent",
                candidate_position=0,
                attempt_number=1,
                status="completed",
                conversation_id=conversation_id,
                candidate_answer="Old response",
            )
        )

    app = FastAPI()
    app.include_router(evals.router, prefix="/api/v1")
    app.include_router(agent_lab_evaluations.router, prefix="/api/v1")
    app.dependency_overrides[evals.get_current_principal] = lambda: principal
    monkeypatch.setattr(evals, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(evals, "get_execution_principal", AsyncMock(return_value=principal))
    monkeypatch.setattr(evals, "_validate_run_agent", AsyncMock())
    enqueue = AsyncMock(side_effect=AssertionError("Historical absence must not enqueue paid work"))
    create_lab = AsyncMock(side_effect=AssertionError("Historical absence must not create a Lab session"))
    chat = AsyncMock(side_effect=AssertionError("Historical absence must not dispatch a provider"))
    monkeypatch.setattr(evals.EvaluationRunService, "create_run", enqueue)
    monkeypatch.setattr(agent_lab_evaluations.lab, "create_agent_lab_session", create_lab)
    monkeypatch.setattr(evals, "_chat_with_agent_impl", chat)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        read = await client.get(f"/api/v1/evals/runs/{run_id}")
        assert read.status_code == 200, read.text
        assert [question["turns"][0]["expected_answer"] for question in read.json()["questions"]] == [
            None,
            "",
            "Supplied reference",
        ]
        rerun = await client.post(
            "/api/v1/evals/runs",
            headers={"Idempotency-Key": uuid4().hex},
            json={
                "source_run_id": run_id,
                "question_set_ids": ["historical-set"],
                "agent_id": "historical-agent",
                "candidates": [{"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}}],
            },
        )
        assert rerun.status_code == 409, rerun.text
        lab = await client.post(f"/api/v1/evals/runs/{run_id}/attempts/{attempt_id}/lab")
        assert lab.status_code == 409, lab.text
        assert (
            lab.json()
            == rerun.json()
            == {
                "detail": (
                    "Historical questions do not meet the current evaluation contract; create a new question set."
                )
            }
        )
    enqueue.assert_not_awaited()
    create_lab.assert_not_awaited()
    chat.assert_not_awaited()
