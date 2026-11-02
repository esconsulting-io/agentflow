"""Protect same-model proposal comparisons and frozen eval inputs across retries."""

from decimal import Decimal
import os
from uuid import uuid4

import pytest
from sqlalchemy import text

from framework.batch import job_store
from framework.database.connection import parse_database_url
from framework.database.postgresql import PostgreSQLDatabase
from framework.evals.datasets import EvaluationQuestionInput
from framework.llm.model_registry import ReasoningConfig
from framework.services import evaluation_run_service
from framework.services.evaluation_run_service import EvaluationModelConfig, EvaluationRunService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_same_model_proposals_preserve_frozen_inputs_overrides_and_retry(monkeypatch):
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def owned_database():
        return database

    monkeypatch.setattr(evaluation_run_service, "get_database", owned_database)
    monkeypatch.setattr(job_store, "get_database", owned_database)
    principal = authenticated_principal_fixture(user_id=canonical_test_user_id(uuid4().hex), tenant_name="lab-test")
    reason = ReasoningConfig(mode="effort", effort="low")
    configs = [
        EvaluationModelConfig(
            model_id="openai/gpt-5.4-mini",
            reasoning=reason,
            request_overrides={"max_tokens": 4096, "prompt_blocks": [{"name": "source_review", "body": text}]},
            label=text,
        )
        for text in ["Search broadly", "Check contradictory sources", "Verify facts", "Check dates", "Read the source"]
    ]
    questions = [
        EvaluationQuestionInput(
            turns=[
                {
                    "question": "Find sources",
                    "expected_answer": "Both sources",
                    "required_tool_calls": ["retrieval"],
                    "forbidden_tool_calls": ["send_email"],
                }
            ],
            eval_environment="demo",
        )
    ]
    # This identifier intentionally has no live question set. Replays use run snapshots.
    arguments = {
        "question_set_ids": ["deleted-source-set"],
        "agent_id": "agent-a",
        "candidates": configs,
        "judge_agent_id": "judge",
        "judge": EvaluationModelConfig(
            model_id="openai/gpt-5.4-mini", reasoning=reason, request_overrides={"max_tokens": 8192}
        ),
        "execution_principal": principal,
        "idempotency_key": uuid4().hex,
        "max_cost_usd": Decimal("1.00"),
        "snapshot_questions": questions,
        "source_evaluation": {
            "run_id": "original",
            "attempt_id": "original-attempt",
            "session_id": "lab-session",
            "candidate_ids": ["proposal-a", "proposal-b", "proposal-c", "proposal-d", "proposal-e"],
            "scope": "attempt",
            "source_config_fingerprint": "a" * 64,
        },
    }
    run_id = None
    try:
        run_id = await EvaluationRunService.create_run(**arguments)
        assert await EvaluationRunService.create_run(**arguments) == run_id
        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None
        assert len(run.questions) == 1
        assert run.questions[0].turns == questions[0].model_dump(mode="json", exclude_none=True)["turns"]
        assert run.questions[0].eval_environment == "demo"
        assert [
            (a.model_id, a.reasoning, a.request_overrides, a.label) for a in run.questions[0].candidate_attempts
        ] == [(c.model_id, reason.model_dump(mode="json"), c.request_overrides, c.label) for c in configs]
        assert await EvaluationRunService.get_judge_request_overrides(run_id=run_id) == {"max_tokens": 8192}
        references = await EvaluationRunService.list_lab_evaluations(session_id="lab-session")
        assert [r.model_dump(exclude_none=True) for r in references] == [
            {
                "run_id": run_id,
                "scope": "attempt",
                "candidate_ids": ["proposal-a", "proposal-b", "proposal-c", "proposal-d", "proposal-e"],
                "source_config_fingerprint": "a" * 64,
            }
        ]
        first = run.questions[0].candidate_attempts[0]
        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE evaluation_runs SET status='completed', active_job_id=NULL WHERE id=:run"), {"run": run_id}
            )
            await session.execute(
                text("UPDATE evaluation_candidate_attempts SET status='failed' WHERE id=:attempt"),
                {"attempt": first.id},
            )
            await session.execute(
                text("UPDATE evaluation_judge_attempts SET status='not_run' WHERE candidate_attempt_id=:attempt"),
                {"attempt": first.id},
            )
        retried_id = await EvaluationRunService.rerun_candidate_attempt(
            run_id=run_id, source_attempt_id=first.id, execution_principal=principal, idempotency_key=uuid4().hex
        )
        retried_run = await EvaluationRunService.get_run(run_id=run_id)
        assert retried_run is not None
        retried = next(a for a in retried_run.questions[0].candidate_attempts if a.id == retried_id)
        assert retried.request_overrides == first.request_overrides
        assert retried.label == first.label
        assert retried.candidate_position == first.candidate_position
        assert retried.attempt_number == 2
        # Labels alone cannot make identical dispatch settings a second candidate.
        with pytest.raises(ValueError, match="distinct configurations"):
            await EvaluationRunService.create_run(
                **{**arguments, "candidates": [configs[0], configs[0]], "idempotency_key": uuid4().hex}
            )
    finally:
        if run_id:
            async with database.async_session_factory() as session, session.begin():
                await session.execute(
                    text("DELETE FROM batch_jobs WHERE metadata->'config'->>'run_id' = :run"), {"run": run_id}
                )
                await session.execute(text("DELETE FROM evaluation_runs WHERE id = :run"), {"run": run_id})
        await database.close()
