"""Saved-agent checks retain their promoted identity and frozen paired scores across retries."""

from decimal import Decimal
from typing import Any, cast
from uuid import uuid4

from fastapi import HTTPException, Request
import pytest
from sqlalchemy import text

from agentflow_core.agents.configuration_service import AgentConfigurationService
from agentflow_core.app.agent_lab.agent_lab_promotions import retain_promotion_evidence
from agentflow_core.app.endpoints import (
    agent_lab,
    agent_lab_post_promotion as checks,
    agent_lab_session_state,
    eval_run_responses,
    evals,
)
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.evaluation_config_integrity import capture_configuration
from agentflow_core.database.connection import get_database
from agentflow_core.evals.datasets import EvaluationQuestionInput
from agentflow_core.evals.evaluation_lab import AgentLabPromotionEvidence
from agentflow_core.evals.judge_contract import capture_judge_contract
from agentflow_core.evals.regression import ProductRunReceipt, product_scoring_receipt
from agentflow_core.evals.run_models import EvaluationModelConfig
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.llm.reasoning import ReasoningConfig
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def score_run(run_id: str, contract, *, target_passes: bool):
    """Persist fixture judge receipts at the provider-result boundary; never invoke a paid model."""
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE evaluation_runs SET status='completed', active_job_id=NULL WHERE id=:id"), {"id": run_id}
        )
        await session.execute(
            text("""UPDATE evaluation_candidate_attempts SET status='completed'
            WHERE question_id IN (SELECT id FROM evaluation_questions WHERE run_id=:id)"""),
            {"id": run_id},
        )
        await session.execute(
            text("""UPDATE evaluation_judge_attempts j SET status='completed',
            judge_contract=CAST(:contract AS jsonb),
            verdict=jsonb_build_object('verdict',
                CASE WHEN a.candidate_position=0 AND :passes THEN 'pass' ELSE 'fail' END,
                'reason','Fixture evidence'),
            turn_verdicts=jsonb_build_array(jsonb_build_object('turn',1,'verdict',
                CASE WHEN a.candidate_position=0 AND :passes THEN 'pass' ELSE 'fail' END,
                'reason','Fixture evidence'))
            FROM evaluation_candidate_attempts a JOIN evaluation_questions q ON q.id=a.question_id
            WHERE j.candidate_attempt_id=a.id AND q.run_id=:id"""),
            {"id": run_id, "contract": contract.model_dump_json(), "passes": target_passes},
        )
    return await EvaluationRunService.get_run(run_id=run_id)


async def test_saved_agent_check_is_explicit_idempotent_and_keeps_original_validation(
    processing_tenant, monkeypatch, tmp_path
):
    from unittest.mock import AsyncMock

    db = await get_database()
    await bootstrap_tenant(db)
    user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("saved-agent-owner"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )
    reasoning = ReasoningConfig(mode="effort", effort="low")
    options = {
        "user_id": user.user_id,
        "description": "Saved agent comparison",
        "parent_ids": [],
        "tool_ids": [],
        "kb_ids": [],
        "skill_ids": [],
        "artifact_ids": [],
        "guardrail_ids": [],
        "llm_config": {
            "model": "openai/gpt-5.4-mini",
            "reasoning": reasoning.model_dump(mode="json"),
            "max_tokens": 4096,
        },
    }
    source = await AgentConfigurationService.create_agent(
        name=f"Source{uuid4().hex}", creation_metadata={"evaluation_origin": {"run_id": "source"}}, **options
    )
    lab = await agent_lab.create_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(candidate_ids=[source.id], title="Saved agent comparison"),
        user,
    )
    configuration = await capture_configuration(source.id, user.user_id)
    contract = capture_judge_contract(
        instructions=evals.JUDGE_INSTRUCTIONS,
        role=evals.EVALUATION_JUDGE_ROLE,
        response_format=cast(dict[str, Any], evals.EVALUATION_JUDGE_RESPONSE_FORMAT),
    )
    validation_id = await EvaluationRunService.create_run(
        question_set_ids=["frozen-held-out"],
        agent_id=source.id,
        candidates=[
            EvaluationModelConfig(
                model_id="openai/gpt-5.4-mini", reasoning=reasoning, request_overrides={"max_tokens": n}
            )
            for n in (4096, 8192)
        ],
        judge_agent_id="EvaluationJudgeAgent",
        judge=EvaluationModelConfig(
            model_id="openai/gpt-5.4-mini", reasoning=reasoning, request_overrides={"max_tokens": 1234}
        ),
        execution_principal=user,
        idempotency_key=uuid4().hex,
        max_cost_usd=Decimal("1"),
        snapshot_questions=[
            EvaluationQuestionInput(turns=[{"question": "A held-out question", "expected_answer": "Evidence"}])
        ],
        agent_configuration=configuration.model_dump(mode="json"),
    )
    validation = ProductRunReceipt.model_validate(
        await score_run(validation_id, contract, target_passes=True), from_attributes=True
    )
    evidence = AgentLabPromotionEvidence(
        session_id=lab.id,
        candidate_id=lab.candidates[0].id,
        message_id="validated-message",
        source_agent_id=source.id,
        baseline=product_scoring_receipt(validation, candidate_position=1),
        validated=product_scoring_receipt(validation, candidate_position=0),
    )
    origin = await retain_promotion_evidence(evidence)
    target = await AgentConfigurationService.create_agent(
        name=f"Target{uuid4().hex}",
        creation_metadata={"agent_lab_origin": origin},
        record_initial_configuration=True,
        **options,
    )
    fingerprint = target.metadata["initial_configuration"]["fingerprint"]
    # Source scoring is subsequently changed; comparison must use the promotion's old score, not these latest verdicts.
    await score_run(validation_id, contract, target_passes=False)
    later_attempt = await EvaluationRunService.rerun_candidate_attempt(
        run_id=validation_id,
        source_attempt_id=evidence.validated.questions[0].candidate_attempt_id,
        execution_principal=user,
        idempotency_key=uuid4().hex,
    )
    assert later_attempt != evidence.validated.questions[0].candidate_attempt_id

    untouched = await checks.saved_agent_evaluation(lab.id, target.id, user)
    assert (untouched.status, untouched.source_passed, untouched.validated_passed) == ("not_started", 0, 1)
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM evaluation_runs WHERE agent_configuration->>'agent_id'=:id"),
                {"id": target.id},
            )
            == 0
        )
    monkeypatch.setattr(checks.evals, "require_runnable_evaluation_models", AsyncMock())
    monkeypatch.setattr(
        checks.evals,
        "evaluation_judge_config",
        AsyncMock(
            return_value=(
                "EvaluationJudgeAgent",
                EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=reasoning),
            )
        ),
    )
    request = checks.SavedAgentEvaluationRequest(configuration_fingerprint=fingerprint, max_cost_usd="0.5")
    http = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    key = uuid4().hex
    first = await checks.evaluate_saved_agent(lab.id, target.id, request, http, key, user)
    duplicate = await checks.evaluate_saved_agent(lab.id, target.id, request, http, key, user)
    assert first.run_id == duplicate.run_id
    with pytest.raises(HTTPException) as conflicting_retry:
        await checks.evaluate_saved_agent(
            lab.id, target.id, request.model_copy(update={"max_cost_usd": "0.75"}), http, key, user
        )
    assert conflicting_retry.value.status_code == 409

    queued = await EvaluationRunService.get_run(run_id=first.run_id)
    assert queued.questions[0].candidate_attempts[0].agent_id == target.id
    assert queued.source_evaluation is None
    assert queued.agent_configuration["purpose"] == "comparison"
    public = await eval_run_responses.evaluation_run_response(queued)
    assert public.agent_configuration.purpose == "comparison"
    assert not any(key.startswith("promotion_") for key in public.agent_configuration.model_dump())
    (tmp_path / "public-run.json").write_text(public.model_dump_json())
    assert queued.agent_configuration["fingerprint"] == fingerprint
    assert queued.questions[0].turns == validation.questions[0].turns
    assert queued.questions[0].candidate_attempts[0].request_overrides is None
    assert await EvaluationRunService.get_judge_request_overrides(run_id=first.run_id) == {"max_tokens": 1234}
    await score_run(first.run_id, contract, target_passes=True)
    measured = await checks.saved_agent_evaluation(lab.id, target.id, user)
    assert (
        measured.comparison,
        measured.source_passed,
        measured.validated_passed,
        measured.saved_agent_passed,
        measured.improved,
        measured.regressed,
        measured.changed_from_validation,
    ) == ("measured", 0, 1, 1, 1, 0, 0)
    # An incomplete rejudge cannot be presented as a measured regression or improvement.
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text("""UPDATE evaluation_judge_attempts SET judge_contract=NULL
            WHERE candidate_attempt_id IN (SELECT a.id FROM evaluation_candidate_attempts a
            JOIN evaluation_questions q ON q.id=a.question_id WHERE q.run_id=:id)"""),
            {"id": first.run_id},
        )
    incomparable = await checks.saved_agent_evaluation(lab.id, target.id, user)
    assert incomparable.comparison == "incomparable"
    assert incomparable.saved_agent_passed is None
    assert incomparable.reason == "An unversioned historical judge attempt is incomparable"
    # Projection failures must not echo private values from malformed historical evidence to a session viewer.
    queued.status = "completed"
    queued.questions[0].scenario_id = {"private": "private-reference-text"}
    invalid_projection = checks._result(target.id, fingerprint, evidence, queued)
    assert invalid_projection.reason == "The saved-agent scoring evidence is incomplete or invalid"
    assert "private-reference-text" not in invalid_projection.model_dump_json()
    with pytest.raises(HTTPException) as conflict:
        await checks.evaluate_saved_agent(
            lab.id,
            target.id,
            request.model_copy(update={"configuration_fingerprint": "f" * 64}),
            http,
            uuid4().hex,
            user,
        )
    assert conflict.value.status_code == 409
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE agents SET description='Changed after creation' WHERE id=:id"), {"id": target.id}
        )
    with pytest.raises(HTTPException) as changed:
        await checks.evaluate_saved_agent(lab.id, target.id, request, http, uuid4().hex, user)
    assert changed.value.status_code == 409
