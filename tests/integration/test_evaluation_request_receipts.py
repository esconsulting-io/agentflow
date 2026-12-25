"""Accepted eval keys survive job deletion and cannot be replayed under another owner or after run removal."""

import asyncio
from decimal import Decimal
import importlib
import json
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.exc import DBAPIError

from agentflow_core.app.endpoints import evals
from agentflow_core.batch import job_store
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import EvaluationRequestReceipt, EvaluationRun
from agentflow_core.evals.datasets import EvaluationQuestionInput
from agentflow_core.evals.run_models import EvaluationModelConfig
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.llm.reasoning import ReasoningConfig
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_create_recovery_is_owned_atomic_concurrent_and_survives_job_deletion(processing_tenant):
    db = await get_database()
    await bootstrap_tenant(db)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("receipt-owner"), tenant_name=processing_tenant
    )
    actor = [principal]
    key = "receipt-" + uuid4().hex
    agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    model = EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig(mode="omitted"))
    arguments = {
        "question_set_ids": ["snapshot"],
        "agent_id": agent.id,
        "candidates": [model],
        "judge_agent_id": "EvaluationJudgeAgent",
        "judge": model,
        "execution_principal": principal,
        "idempotency_key": key,
        "max_cost_usd": Decimal("0.25"),
        "snapshot_questions": [
            EvaluationQuestionInput(
                turns=[{"question": "Private fixture question", "expected_answer": "Fixture answer"}]
            )
        ],
    }
    accepted = await asyncio.gather(
        EvaluationRunService.create_run(**arguments), EvaluationRunService.create_run(**arguments)
    )
    assert accepted[0] == accepted[1]
    run_id = accepted[0]
    app = FastAPI()
    app.include_router(evals.router, prefix="/api/v1")
    app.dependency_overrides[evals.get_current_principal] = lambda: actor[0]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path = f"/api/v1/evals/requests/{key}"
        cancelled_key = "cancelled-" + uuid4().hex
        cancelled_path = f"/api/v1/evals/requests/{cancelled_key}"
        fenced = await client.post(cancelled_path + "/cancel")
        assert fenced.status_code == 200, fenced.text
        assert fenced.json()["cancel_requested"] is True and fenced.json()["run_id"] is None
        assert (await client.post(cancelled_path + "/cancel")).json() == fenced.json()
        with pytest.raises(ValueError, match="request was cancelled"):
            await EvaluationRunService.create_run(**{**arguments, "idempotency_key": cancelled_key})
        race_key = "race-" + uuid4().hex
        race_path = f"/api/v1/evals/requests/{race_key}"
        raced = await asyncio.gather(
            EvaluationRunService.create_run(**{**arguments, "idempotency_key": race_key}),
            client.post(race_path + "/cancel"),
            return_exceptions=True,
        )
        # Retrying cancellation also completes a cancellation interrupted after its durable intent committed.
        final_cancel = await client.post(race_path + "/cancel")
        assert final_cancel.status_code == 200, final_cancel.text
        assert final_cancel.json()["cancel_requested"] is True
        if isinstance(raced[0], Exception):
            assert isinstance(raced[0], ValueError) and "cancelled" in str(raced[0])
            assert final_cancel.json()["run_id"] is None
        else:
            assert final_cancel.json()["run_id"] == raced[0]
            stopped = await EvaluationRunService.get_run(run_id=raced[0])
            assert stopped.status == "cancelled"
        recovered = await client.get(path)
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["run_id"] == run_id and recovered.json()["owner_user_id"] == principal.user_id
        assert recovered.json()["tenant_name"] == processing_tenant and len(recovered.json()["authority_sha256"]) == 64
        assert "Private fixture question" not in recovered.text and "token_claims" not in recovered.text
        actor[0] = authenticated_principal_fixture(
            user_id=canonical_test_user_id("receipt-other"), tenant_name=processing_tenant
        )
        assert (await client.get(path)).json()["run_id"] is None
        actor[0] = principal.model_copy(update={"tenant_name": "another-tenant"})
        assert (await client.get(path)).json()["run_id"] is None
        actor[0] = principal
        with pytest.raises(ValueError, match="different evaluation request"):
            await EvaluationRunService.create_run(**{**arguments, "max_cost_usd": Decimal("0.50")})
        async with db.async_session_factory() as sql, sql.begin():
            stored = await sql.get(EvaluationRun, run_id)
            job_id = stored.active_job_id
            stored.status = "completed"
            await sql.execute(text("UPDATE batch_jobs SET status='completed' WHERE id=:id"), {"id": job_id})
        assert await job_store.delete_job(job_id)
        assert await EvaluationRunService.create_run(**arguments) == run_id
        assert (await client.get(path)).json()["run_id"] == run_id
        async with db.async_session_factory() as sql:
            receipts = (
                await sql.scalars(
                    select(EvaluationRequestReceipt).where(EvaluationRequestReceipt.idempotency_key == key)
                )
            ).all()
            assert len(receipts) == 1
        async with db.async_session_factory() as sql, sql.begin():
            await sql.execute(delete(EvaluationRun).where(EvaluationRun.id == run_id))
        removed = await client.get(path)
        assert removed.status_code == 409 and "removed" in removed.text
        with pytest.raises(ValueError, match="cannot be reused"):
            await EvaluationRunService.create_run(**arguments)
        async with db.async_session_factory() as sql:
            retained = await sql.scalar(
                select(EvaluationRequestReceipt).where(EvaluationRequestReceipt.idempotency_key == key)
            )
            assert retained.run_id is None


async def test_populated_old_jobs_upgrade_in_bounded_pages_and_refuse_conflicting_requests(processing_tenant):
    db = await get_database()
    url = db.engine.url.set(drivername="postgresql+psycopg")
    engine = create_engine(url)
    schema = "eval_request_upgrade_" + uuid4().hex
    revision = importlib.import_module("agentflow_core.migrations.versions.0419_eval_request_receipts")
    try:
        with engine.connect() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET search_path TO "{schema}"'))
            connection.execute(text("CREATE TABLE evaluation_runs (LIKE public.evaluation_runs INCLUDING ALL)"))
            connection.execute(text("CREATE TABLE batch_jobs (LIKE public.batch_jobs INCLUDING ALL)"))
            connection.execute(
                text("""INSERT INTO evaluation_runs(id,owner_user_id,status,judge_model_id,
                    judge_reasoning,question_set_ids,created_at,updated_at)
                SELECT 'run-'||n,'old-owner','completed','fixture','{}','[]',now(),now()
                FROM generate_series(1,1026)n""")
            )
            connection.execute(
                text("""INSERT INTO batch_jobs(id,created_by_user_id,status,metadata)
                SELECT 'legacy-'||lpad(n::text,4,'0'),'old-owner','completed',jsonb_build_object(
                    'tenant_id','old-tenant','idempotency_key','evaluation:create:key-'||n,
                    'config',jsonb_build_object('run_id','run-'||n,'request_fingerprint',repeat('a',64)))
                FROM generate_series(1,1025)n""")
            )
            connection.execute(
                text("""INSERT INTO batch_jobs(id,created_by_user_id,status,metadata)
                VALUES('zz-incomplete','old-owner','completed',CAST(:metadata AS jsonb))"""),
                {
                    "metadata": json.dumps(
                        {
                            "tenant_id": "old-tenant",
                            "idempotency_key": "evaluation:create:incomplete",
                            "config": {"run_id": "run-1026"},
                        }
                    )
                },
            )
            connection.commit()
            context = MigrationContext.configure(connection)
            with (
                pytest.raises(DBAPIError, match="evidence is incomplete"),
                context.begin_transaction(),
                Operations.context(context),
            ):
                revision.upgrade()
            connection.rollback()
            assert connection.scalar(text("SELECT count(*) FROM evaluation_request_receipts")) == 1024
            assert connection.scalar(text("SELECT count(*) FROM evaluation_runs")) == 1026
            connection.execute(text("DELETE FROM batch_jobs WHERE id='zz-incomplete'"))
            connection.commit()
            context = MigrationContext.configure(connection)
            with context.begin_transaction(), Operations.context(context):
                revision.upgrade()
            assert connection.scalar(text("SELECT count(*) FROM evaluation_request_receipts")) == 1025
            connection.execute(text("DELETE FROM batch_jobs WHERE id='legacy-0001'"))
            connection.commit()
            assert (
                connection.scalar(text("SELECT run_id FROM evaluation_request_receipts WHERE idempotency_key='key-1'"))
                == "run-1"
            )
            with pytest.raises(DBAPIError, match="conflicts with retained evidence"):
                connection.execute(
                    text("""INSERT INTO batch_jobs(id,created_by_user_id,status,metadata)
                    VALUES('new-old-writer','old-owner','completed',CAST(:metadata AS jsonb))"""),
                    {
                        "metadata": json.dumps(
                            {
                                "tenant_id": "old-tenant",
                                "idempotency_key": "evaluation:create:key-1",
                                "config": {"run_id": "run-1026", "request_fingerprint": "b" * 64},
                            }
                        )
                    },
                )
            connection.rollback()
            connection.execute(text("DELETE FROM evaluation_runs WHERE id='run-1'"))
            connection.commit()
            assert (
                connection.scalar(text("SELECT run_id FROM evaluation_request_receipts WHERE idempotency_key='key-1'"))
                is None
            )
            with pytest.raises(DBAPIError, match="cannot be deleted"):
                connection.execute(text("DELETE FROM evaluation_request_receipts WHERE idempotency_key='key-1'"))
            connection.rollback()
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()
