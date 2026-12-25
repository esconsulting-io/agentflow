"""Protect same-model proposal comparisons and frozen eval inputs across retries."""

from decimal import Decimal
import json
import os
from uuid import uuid4

import pytest
from sqlalchemy import text

from agentflow_core.batch import job_items, job_store
from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.evals.datasets import EvaluationQuestionInput
from agentflow_core.evals.run_models import EvaluationModelConfig
from agentflow_core.evaluation_runs import evaluation_run_service, reports as run_reports
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.llm.reasoning import ReasoningConfig
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_same_model_proposals_preserve_frozen_inputs_overrides_and_retry(monkeypatch):
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def owned_database():
        return database

    monkeypatch.setattr(evaluation_run_service, "get_database", owned_database)
    monkeypatch.setattr(run_reports, "get_database", owned_database)
    monkeypatch.setattr(job_store, "get_database", owned_database)
    monkeypatch.setattr(job_items, "get_database", owned_database)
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
                "status": "queued",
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


@pytest.mark.usefixtures("processing_tenant")
async def test_promotion_compares_latest_persisted_baseline_and_draft_verdicts(processing_tenant):
    from fastapi import HTTPException

    from agentflow_core.app.agent_lab_winner import _require_paired_improvement
    from agentflow_core.database.connection import get_async_session
    from agentflow_core.evals.evaluation_lab import EvaluationLabRunLink, EvaluationLabSource
    from agentflow_core.evals.judge_contract import capture_judge_contract

    reasoning = ReasoningConfig(mode="effort", effort="low")
    contract = capture_judge_contract(instructions="Fixture rubric", role="Fixture judge", response_format={})
    source = EvaluationLabSource(
        run_id="original",
        attempt_id="original-attempt",
        question_id="original-question",
        turns=[{"question": "Original question", "expected_answer": "Original answer"}],
        eval_environment=None,
        judge_model_id="openai/gpt-5.4-mini",
        judge_reasoning=reasoning,
        judge_max_tokens=4096,
        judge_contract=contract,
        runtime_overrides={
            "model": "openai/gpt-5.4-mini",
            "reasoning": reasoning.model_dump(mode="json"),
            "max_tokens": 4096,
            "temperature": 1.0,
        },
        verdict={"verdict": "fail", "reason": "Original failure"},
    )
    link = EvaluationLabRunLink(
        run_id="original",
        attempt_id="original-attempt",
        session_id="session",
        candidate_ids=["draft"],
        scope="question_set",
        baseline_candidate_position=1,
        validation_question_set_ids=["held-out"],
    )
    principal = authenticated_principal_fixture(user_id="owner", tenant_name=processing_tenant)
    run_id = await EvaluationRunService.create_run(
        question_set_ids=["held-out"],
        agent_id="source-agent",
        candidates=[
            EvaluationModelConfig(
                model_id="openai/gpt-5.4-mini",
                reasoning=reasoning,
                request_overrides={"max_tokens": 4096, "temperature": value},
                label=label,
            )
            for value, label in [(0.0, "Draft"), (1.0, "Baseline")]
        ],
        judge_agent_id="judge",
        judge=EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=reasoning),
        execution_principal=principal,
        idempotency_key=uuid4().hex,
        max_cost_usd=Decimal("1"),
        snapshot_questions=[
            EvaluationQuestionInput(turns=[{"question": "Held-out question", "expected_answer": "Evidence"}])
        ],
        source_evaluation=link.model_dump(mode="json", exclude_none=True),
    )

    async def persist_verdicts(draft, baseline):
        async with get_async_session() as session, session.begin():
            await session.execute(
                text("UPDATE evaluation_runs SET status='completed', active_job_id=NULL WHERE id=:run"), {"run": run_id}
            )
            await session.execute(
                text("""
                UPDATE evaluation_candidate_attempts SET status='completed'
                WHERE question_id IN (SELECT id FROM evaluation_questions WHERE run_id=:run)
            """),
                {"run": run_id},
            )
            await session.execute(
                text("""
                UPDATE evaluation_judge_attempts j SET status='completed',
                    model_id=:judge_model, reasoning=CAST(:judge_reasoning AS jsonb),
                    judge_contract=CAST(:contract AS jsonb), verdict=jsonb_build_object(
                    'verdict', CASE WHEN a.candidate_position=0 THEN :draft ELSE :baseline END,
                    'reason','Fixture evidence')
                FROM evaluation_candidate_attempts a JOIN evaluation_questions q ON q.id=a.question_id
                WHERE j.candidate_attempt_id=a.id AND q.run_id=:run
            """),
                {
                    "run": run_id,
                    "draft": draft,
                    "baseline": baseline,
                    "contract": contract.model_dump_json(),
                    "judge_model": source.judge_model_id,
                    "judge_reasoning": reasoning.model_dump_json(),
                },
            )
        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None
        return run

    for draft, baseline in [("fail", "fail"), ("fail", "pass"), ("pass", "pass")]:
        run = await persist_verdicts(draft, baseline)
        with pytest.raises(HTTPException) as error:
            _require_paired_improvement(run, EvaluationLabRunLink.model_validate(run.source_evaluation), 0, source)
        assert error.value.status_code == 409
        assert error.value.detail.startswith("No measured improvement over the paired baseline")
    run = await persist_verdicts("pass", "fail")
    _require_paired_improvement(run, EvaluationLabRunLink.model_validate(run.source_evaluation), 0, source)

    # A successful score cannot conceal mixed or unknown judge provenance after rejudging one answer.
    changed_contract = capture_judge_contract(instructions="Changed rubric", role="Fixture judge", response_format={})
    for changes in (
        {"judge_contract": None},
        {"judge_contract": changed_contract.model_dump(mode="json")},
        {"model_id": "openai/gpt-5.4"},
        {"reasoning": ReasoningConfig(mode="effort", effort="high").model_dump(mode="json")},
    ):
        await persist_verdicts("pass", "fail")
        key, value = next(iter(changes.items()))
        assignment = f"{key} = CAST(:value AS jsonb)" if key != "model_id" else "model_id = :value"
        async with get_async_session() as session, session.begin():
            await session.execute(
                text(f"""UPDATE evaluation_judge_attempts SET {assignment}
                    WHERE candidate_attempt_id IN (SELECT a.id FROM evaluation_candidate_attempts a
                    JOIN evaluation_questions q ON q.id=a.question_id
                    WHERE q.run_id=:run AND a.candidate_position=0)"""),
                {"run": run_id, "value": value if key == "model_id" or value is None else json.dumps(value)},
            )
        run = await EvaluationRunService.get_run(run_id=run_id)
        with pytest.raises(HTTPException) as failure:
            _require_paired_improvement(run, link, 0, source)
        assert failure.value.status_code == 409
        assert "rubric" in failure.value.detail
    run = await persist_verdicts("pass", "fail")
    with pytest.raises(HTTPException, match="original judge rubric is unversioned"):
        _require_paired_improvement(run, link, 0, source.model_copy(update={"judge_contract": None}))
