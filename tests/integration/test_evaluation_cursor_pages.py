"""Live evaluation continuation survives newer inserts, status changes and deleted anchors."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy import event, insert, update

from agentflow_core.app.endpoints import evals
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import EvaluationRun
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_evaluation_page_retains_ties_after_insert_delete_and_status_change(processing_tenant):
    db = await get_database()
    actor = authenticated_principal_fixture(user_id=canonical_test_user_id("eval-page"), tenant_name=processing_tenant)
    stamp = datetime(2026, 11, 1, tzinfo=timezone.utc)
    prefix = "page_" + uuid4().hex
    ids = [f"{prefix}_{i}" for i in range(5)]

    def row(id, *, created=stamp, preview=False):
        return {
            "id": id,
            "name": f"Named {id}" if id == ids[4] else None,
            "owner_user_id": actor.user_id,
            "status": "completed",
            "created_at": created,
            "updated_at": created,
            "question_set_ids": [],
            "judge_model_id": "openai/gpt-5.4",
            "judge_reasoning": {"mode": "omitted"},
            "agent_configuration": {"skill_preview": True} if preview else None,
        }

    async with db.async_session_factory() as session, session.begin():
        await session.execute(insert(EvaluationRun), [row(id) for id in ids] + [row(prefix + "_preview", preview=True)])
    app = FastAPI()
    app.include_router(evals.router, prefix="/api/v1")
    app.dependency_overrides[evals.get_current_principal] = lambda: actor
    statements = []

    def record(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        event.listen(db.engine.sync_engine, "before_cursor_execute", record)
        try:
            first = await client.get("/api/v1/evals/runs/page", params={"limit": 2})
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", record)
        assert first.status_code == 200, first.text
        assert [item["id"] for item in first.json()["items"]] == ids[:2:-1]
        assert [item["name"] for item in first.json()["items"]] == [f"Named {ids[4]}", None]
        assert len(statements) == 2  # page-bound aggregates and coverage; no total or per-run detail reads
        cursor = first.json()["next_cursor"]
        assert isinstance(cursor, str)
        async with db.async_session_factory() as session, session.begin():
            await session.execute(insert(EvaluationRun), row(prefix + "_new", created=stamp + timedelta(days=1)))
            await session.execute(EvaluationRun.__table__.delete().where(EvaluationRun.id == ids[3]))
            await session.execute(
                update(EvaluationRun)
                .where(EvaluationRun.id == ids[2])
                .values(status="running", updated_at=stamp + timedelta(days=2))
            )
        second = await client.get("/api/v1/evals/runs/page", params={"limit": 2, "cursor": cursor})
        assert second.status_code == 200, second.text
        assert [item["id"] for item in second.json()["items"]] == [ids[2], ids[1]]
        assert second.json()["items"][0]["status"] == "running"
        third = await client.get("/api/v1/evals/runs/page", params={"limit": 2, "cursor": second.json()["next_cursor"]})
        assert [item["id"] for item in third.json()["items"]] == [ids[0]]
        assert third.json()["next_cursor"] is None
        malformed = await client.get("/api/v1/evals/runs/page", params={"cursor": cursor + "="})
        assert malformed.status_code == 400
        app.dependency_overrides[evals.get_current_principal] = lambda: actor.model_copy(
            update={"identity": actor.identity.model_copy(update={"subject": "different"})}
        )
        refused = await client.get("/api/v1/evals/runs/page", params={"cursor": cursor})
        assert refused.status_code == 400, refused.text


async def test_evaluation_seek_index_bounds_deep_page_without_changing_rows(processing_tenant):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import select, text, tuple_

    db = await get_database()
    stamp = datetime(2026, 11, 1, tzinfo=timezone.utc)
    owner = canonical_test_user_id("deep-eval-page")
    rows = [
        {
            "id": f"deep_{i:05d}",
            "owner_user_id": owner,
            "status": "completed",
            "created_at": stamp + timedelta(seconds=i),
            "updated_at": stamp,
            "question_set_ids": [],
            "judge_model_id": "openai/gpt-5.4",
            "judge_reasoning": {"mode": "omitted"},
        }
        for i in range(2400)
    ]
    async with db.async_session_factory() as session, session.begin():
        await session.execute(insert(EvaluationRun), rows)
    migration = importlib.import_module("agentflow_core.migrations.versions.0432_evaluation_cursor_index")

    def round_trip(connection):
        context = MigrationContext.configure(connection)
        original = migration.op
        migration.op = Operations(context)
        try:
            with context.begin_transaction():
                migration.downgrade()
                migration.upgrade()
                migration.upgrade()  # Completed concurrent builds are retained on retry.
        finally:
            migration.op = original

    async with db.engine.connect() as connection:
        await connection.run_sync(round_trip)
    statement = (
        select(EvaluationRun.id)
        .where(
            text("(evaluation_runs.agent_configuration ->> 'skill_preview') IS NULL"),
            tuple_(EvaluationRun.created_at, EvaluationRun.id) < (stamp + timedelta(seconds=2000), "deep_02000"),
        )
        .order_by(EvaluationRun.created_at.desc(), EvaluationRun.id.desc())
        .limit(20)
    )
    async with db.async_session_factory() as session:
        await session.execute(text("ANALYZE evaluation_runs"))
        assert list(await session.scalars(statement)) == [f"deep_{i:05d}" for i in range(1999, 1979, -1)]
        plan = await session.scalar(
            text(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "
                + str(statement.compile(dialect=db.engine.dialect, compile_kwargs={"literal_binds": True}))
            )
        )
        retained = (await session.execute(select(EvaluationRun.__table__).order_by(EvaluationRun.id))).mappings().all()
    assert [{key: row[key] for key in expected} for row, expected in zip(retained, rows, strict=True)] == rows

    def nodes(node):
        yield node
        for child in node.get("Plans", []):
            yield from nodes(child)

    operations = list(nodes(plan[0]["Plan"]))
    assert any(node.get("Index Name") == "idx_evaluation_runs_public_created" for node in operations), plan
    assert sum(node.get("Rows Removed by Filter", 0) for node in operations) <= 20, plan
    assert all(node["Node Type"] != "Sort" for node in operations), plan
    assert sum(node["Actual Rows"] for node in operations if "Scan" in node["Node Type"]) <= 40, plan


async def test_saved_question_set_cursor_survives_edit_insert_and_deleted_anchor(processing_tenant):
    from sqlalchemy import delete

    from agentflow_core.database.migration_models import EvaluationQuestionSet
    from agentflow_core.evals.datasets import EvaluationQuestionInput, QuestionTurn
    from agentflow_core.evals.question_set_persistence import EvaluationQuestionSetInput
    from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService

    actor = authenticated_principal_fixture(
        user_id=canonical_test_user_id("saved-set-page"), tenant_name=processing_tenant
    )
    db = await get_database()
    ids = []
    for name in ["Earlier", "Middle", "Recent"]:
        ids.append(
            await EvaluationRunService.create_question_set(
                owner_user_id=actor.user_id,
                question_set=EvaluationQuestionSetInput(
                    name=name,
                    questions=[
                        EvaluationQuestionInput(turns=[QuestionTurn(question="Which color?", expected_answer="teal")])
                    ],
                ),
            )
        )
    async with db.async_session_factory() as session, session.begin():
        for index, id in enumerate(ids):
            await session.execute(
                update(EvaluationQuestionSet)
                .where(EvaluationQuestionSet.id == id)
                .values(
                    created_at=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=index),
                    updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                )
            )
    app = FastAPI()
    app.include_router(evals.router, prefix="/api/v1")
    app.dependency_overrides[evals.get_current_principal] = lambda: actor
    path = "/api/v1/evals/question-sets/page"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        first = await client.get(path, params={"limit": 2})
        assert first.status_code == 200, first.text
        assert [item["id"] for item in first.json()["items"]] == ids[:0:-1]
        assert all(item["owner_user_id"] == actor.user_id for item in first.json()["items"])
        new = await EvaluationRunService.create_question_set(
            owner_user_id=actor.user_id,
            question_set=EvaluationQuestionSetInput(
                name="New saved set",
                questions=[
                    EvaluationQuestionInput(turns=[QuestionTurn(question="Which color?", expected_answer="teal")])
                ],
            ),
        )
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(EvaluationQuestionSet).where(EvaluationQuestionSet.id == ids[1]))
            await session.execute(
                update(EvaluationQuestionSet)
                .where(EvaluationQuestionSet.id == ids[0])
                .values(name="Edited earlier", updated_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
            )
        next_page = await client.get(path, params={"limit": 2, "cursor": first.json()["next_cursor"]})
        assert next_page.status_code == 200, next_page.text
        assert [(item["id"], item["name"]) for item in next_page.json()["items"]] == [(ids[0], "Edited earlier")]
        assert next_page.json()["next_cursor"] is None
        assert new not in [item["id"] for item in next_page.json()["items"]]
        wrong_listing = await client.get("/api/v1/evals/runs/page", params={"cursor": first.json()["next_cursor"]})
        assert wrong_listing.status_code == 400
