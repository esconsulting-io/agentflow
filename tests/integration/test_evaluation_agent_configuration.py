"""Saved baselines remain immutable, idempotent and disjoint from separate-set checks."""

from contextlib import asynccontextmanager
from decimal import Decimal
import importlib
import os
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa
from sqlalchemy import delete, func, select, text

from app.endpoints.evals import EvaluationRunCreateRequest, _run_again_configurations
from framework.batch import job_store
from framework.database.connection import parse_database_url
from framework.database.migration_models import Agent, BatchJob, EvaluationRun
from framework.database.postgresql import PostgreSQLDatabase
from framework.evals.datasets import EvaluationQuestionInput, QuestionTurn
from framework.llm.model_registry import ReasoningConfig
from framework.models.evaluation_configuration import EvaluationAgentConfiguration
from framework.services import evaluation_config_integrity as integrity, evaluation_run_service
from framework.services.evaluation_run_service import (
    EvaluationModelConfig,
    EvaluationQuestionSetInput,
    EvaluationRunService,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


def test_configuration_migration_preserves_old_rows_and_refuses_to_discard_saved_baselines(monkeypatch):
    migration = importlib.import_module("migrations.versions.0307_evaluation_lab_configurations")
    engine = sa.create_engine(
        parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    )
    try:
        with engine.begin() as connection:
            connection.execute(
                text("CREATE TEMP TABLE evaluation_runs (id TEXT PRIMARY KEY, status TEXT) ON COMMIT DROP")
            )
            connection.execute(text("INSERT INTO evaluation_runs VALUES ('original','completed')"))
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration._upgrade_evaluation_agent_configuration()
            assert connection.execute(text("SELECT status,agent_configuration FROM evaluation_runs")).one() == (
                "completed",
                None,
            )
            connection.execute(
                text("UPDATE evaluation_runs SET agent_configuration=CAST(:saved AS jsonb)"), {"saved": '{"version":1}'}
            )
            with pytest.raises(RuntimeError, match="must be preserved"):
                migration._downgrade_evaluation_agent_configuration()
            assert connection.execute(text("SELECT agent_configuration FROM evaluation_runs")).scalar_one() == {
                "version": 1
            }
            connection.execute(text("UPDATE evaluation_runs SET agent_configuration=NULL"))
            migration._downgrade_evaluation_agent_configuration()
            assert connection.execute(text("SELECT id,status FROM evaluation_runs")).one() == ("original", "completed")
    finally:
        engine.dispose()


async def test_saved_configuration_survives_idempotency_and_rejects_drift_and_reused_validation_questions(monkeypatch):
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def owned_database():
        return database

    @asynccontextmanager
    async def owned_session():
        async with database.async_session_factory() as session:
            yield session

    monkeypatch.setattr(evaluation_run_service, "get_database", owned_database)
    monkeypatch.setattr(job_store, "get_database", owned_database)
    monkeypatch.setattr(integrity, "get_async_session", owned_session)
    agent_id = f"saved-config-{uuid4().hex}"
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(uuid4().hex), tenant_name=os.environ["TENANT"]
    )
    config = EvaluationModelConfig(
        model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig(mode="effort", effort="low")
    )
    set_ids, run_ids = [], []
    try:
        async with database.async_session_factory() as session, session.begin():
            session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False, llm_config={"model": config.model_id}))
        for question, guidance in [
            ("What changed?", "Mention the update"),
            ("WHAT   changed?", "Different guidance"),
            ("Who owns the rollout?", "Identify the owner"),
        ]:
            set_ids.append(
                await EvaluationRunService.create_question_set(
                    owner_user_id=principal.user_id,
                    question_set=EvaluationQuestionSetInput(
                        name=uuid4().hex,
                        questions=[
                            EvaluationQuestionInput(turns=[QuestionTurn(question=question, expected_answer=guidance)])
                        ],
                    ),
                )
            )
        args = {
            "agent_id": agent_id,
            "candidates": [config],
            "judge_agent_id": "test-judge",
            "judge": config,
            "execution_principal": principal,
            "max_cost_usd": Decimal("1.00"),
        }
        key = uuid4().hex
        baseline_id = await EvaluationRunService.create_run(
            **args, question_set_ids=[set_ids[0]], idempotency_key=key, record_agent_configuration=True
        )
        run_ids.append(baseline_id)
        baseline = await EvaluationRunService.get_run(run_id=baseline_id)
        saved = EvaluationAgentConfiguration.model_validate(baseline.agent_configuration)
        assert saved.agent_id == agent_id
        assert saved.baseline_run_id is None
        assert saved.definition["agents"][0]["verbosity"] == "medium"
        request = EvaluationRunCreateRequest(
            source_run_id=baseline_id,
            question_set_ids=[set_ids[0]],
            agent_id=agent_id,
            candidates=[
                {
                    "model_id": config.model_id,
                    "reasoning": {"mode": "effort", "effort": "high"},
                    "source_candidate_position": 0,
                }
            ],
        )
        configurations, _, _, replay = await _run_again_configurations(request)
        assert replay["fingerprint"] == saved.fingerprint
        assert replay["captured_at"] == saved.model_dump(mode="json")["captured_at"]
        assert replay["baseline_run_id"] == baseline_id
        assert replay["purpose"] == "comparison"
        assert configurations[0].reasoning.effort == "high"
        validation = saved.model_copy(
            update={
                "purpose": "validation",
                "source_run_id": baseline_id,
                "baseline_run_id": baseline_id,
                "source_candidate_position": 0,
            }
        ).model_dump(mode="json")
        async with database.async_session_factory() as session:
            before = (
                await session.scalar(select(func.count()).select_from(EvaluationRun)),
                await session.scalar(select(func.count()).select_from(BatchJob)),
            )
        with pytest.raises(ValueError, match="choose different validation questions"):
            await EvaluationRunService.create_run(
                **args, question_set_ids=[set_ids[1]], idempotency_key=uuid4().hex, agent_configuration=validation
            )
        async with database.async_session_factory() as session:
            after = (
                await session.scalar(select(func.count()).select_from(EvaluationRun)),
                await session.scalar(select(func.count()).select_from(BatchJob)),
            )
        assert after == before
        validation_id = await EvaluationRunService.create_run(
            **args, question_set_ids=[set_ids[2]], idempotency_key=uuid4().hex, agent_configuration=validation
        )
        run_ids.append(validation_id)
        checked = await EvaluationRunService.get_agent_configuration(run_id=validation_id)
        assert checked["definition"] == saved.definition
        assert checked["baseline_run_id"] == baseline_id
        async with database.async_session_factory() as session, session.begin():
            agent = await session.get(Agent, agent_id)
            agent.verbosity = "high"
        assert (
            await EvaluationRunService.create_run(
                **args, question_set_ids=[set_ids[0]], idempotency_key=key, record_agent_configuration=True
            )
            == baseline_id
        )
        assert await EvaluationRunService.get_agent_configuration(run_id=baseline_id) == saved.model_dump(mode="json")
        with pytest.raises(ValueError, match="assigned resources changed"):
            await EvaluationRunService.create_run(
                **args, question_set_ids=[set_ids[0]], idempotency_key=uuid4().hex, agent_configuration=replay
            )
    finally:
        async with database.async_session_factory() as session, session.begin():
            await session.execute(delete(BatchJob).where(BatchJob.job_metadata["config"]["run_id"].astext.in_(run_ids)))
            await session.execute(delete(EvaluationRun).where(EvaluationRun.id.in_(run_ids)))
            await session.execute(delete(Agent).where(Agent.id == agent_id))
        for set_id in set_ids:
            await EvaluationRunService.delete_question_set(question_set_id=set_id)
        await database.close()
