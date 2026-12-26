"""Repetitions are independent work slots; retries never become extra statistical samples."""

from decimal import Decimal
from typing import Any, cast
from uuid import uuid4

import pytest

from agentflow_core.agents.configuration_service import AgentConfigurationService
from agentflow_core.app.endpoints import agent_lab_post_promotion, eval_run_responses, evals
from agentflow_core.app.endpoints.eval_run_again import run_again_questions
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.evaluation_config_integrity import capture_configuration, configuration_fingerprint
from agentflow_core.database.connection import get_database
from agentflow_core.evals.datasets import EvaluationQuestionInput
from agentflow_core.evals.evaluation_lab import AgentLabPromotionEvidence, EvaluationLabRunLink
from agentflow_core.evals.judge_contract import capture_judge_contract
from agentflow_core.evals.regression import ProductRunReceipt, product_scoring_receipt, request_overrides_digest
from agentflow_core.evals.run_models import EvaluationModelConfig
from agentflow_core.evals.trials import trial_summary
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import use_platform_provider_keys
from tests.integration.test_agent_lab_post_promotion import score_run

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_repeated_trials_persist_fresh_slots_replay_and_retain_every_promotion_sample(
    processing_tenant, monkeypatch
):
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY")
    service = get_tenant_llm_service()
    policy = await service.get_model_policy(processing_tenant)
    await service.set_model_availability(
        processing_tenant,
        disabled_providers=[],
        enabled_models=sorted(policy.enabled_models | {"openai/gpt-5.4-mini"}),
        updated_by="trial-owner",
    )
    db = await get_database()
    await bootstrap_tenant(db)
    user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("trial-owner"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )
    reasoning = ReasoningConfig(mode="effort", effort="low")
    agent = await AgentConfigurationService.create_agent(
        name=f"Trials{uuid4().hex}",
        description="Trial regression",
        user_id=user.user_id,
        parent_ids=[],
        tool_ids=[],
        kb_ids=[],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
        llm_config={"model": "openai/gpt-5.4-mini", "reasoning": reasoning.model_dump(mode="json")},
    )
    configuration = await capture_configuration(agent.id, user.user_id)
    models = [
        EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=reasoning),
        EvaluationModelConfig(
            model_id="openai/gpt-5.4-mini", reasoning=reasoning, request_overrides={"max_tokens": 1000}
        ),
    ]
    questions = [
        EvaluationQuestionInput(
            turns=[{"question": f"Question {i}", "expected_answer": "Expected"}],
            scenario_id=f"trial-{i}",
            tool_effects_mode="isolated" if i == 0 else "live",
        )
        for i in range(2)
    ]
    link = EvaluationLabRunLink(
        run_id="original",
        attempt_id="original-attempt",
        session_id="trial-session",
        candidate_ids=["draft"],
        scope="question_set",
        baseline_candidate_position=1,
        source_config_fingerprint=await configuration_fingerprint(agent.id, user.user_id),
        trials_per_question=3,
    )
    args = {
        "question_set_ids": ["frozen"],
        "agent_id": agent.id,
        "candidates": models,
        "judge_agent_id": agent.id,
        "judge": models[0],
        "execution_principal": user,
        "idempotency_key": uuid4().hex,
        "max_cost_usd": Decimal("0.50"),
        "snapshot_questions": questions,
        "source_evaluation": link.model_dump(mode="json"),
        "agent_configuration": configuration.model_dump(mode="json"),
        "repeat_questions": 3,
    }
    run_id = await EvaluationRunService.create_run(**args)
    assert await EvaluationRunService.create_run(**args) == run_id
    with pytest.raises(ValueError, match="Idempotency"):
        await EvaluationRunService.create_run(**{**args, "repeat_questions": 2})
    with pytest.raises(ValueError, match="positive shared run cap"):
        await EvaluationRunService.create_run(**{**args, "idempotency_key": uuid4().hex, "max_cost_usd": None})
    with pytest.raises(ValueError, match="1000"):
        await EvaluationRunService.create_run(
            **{
                **args,
                "idempotency_key": uuid4().hex,
                "snapshot_questions": questions * 84,
            }
        )
    run = await EvaluationRunService.get_run(run_id=run_id)
    assert run is not None
    assert run.trials_per_question == 3
    assert len(run.questions) == 6
    assert len({q.id for q in run.questions}) == 6
    assert len({a.id for q in run.questions for a in q.candidate_attempts}) == 12
    assert all(a.attempt_number == 1 for q in run.questions for a in q.candidate_attempts)
    request = evals.EvaluationRunCreateRequest(
        source_run_id=run_id,
        question_set_ids=["frozen"],
        agent_id=agent.id,
        candidates=[
            {
                "model_id": models[0].model_id,
                "reasoning": reasoning.model_dump(mode="json"),
                "source_candidate_position": 0,
            }
        ],
        max_cost_usd="0.50",
    )
    _, _, frozen = await run_again_questions(request)
    assert frozen == questions
    contract = capture_judge_contract(
        instructions=evals.JUDGE_INSTRUCTIONS,
        role=evals.EVALUATION_JUDGE_ROLE,
        response_format=cast(dict[str, Any], evals.EVALUATION_JUDGE_RESPONSE_FORMAT),
    )
    run = await score_run(run_id, contract, target_passes=True)
    receipt = ProductRunReceipt.model_validate(run, from_attributes=True)
    summary = trial_summary(receipt, link)
    assert summary.status == "available"
    assert summary.question_count == 2
    candidate = summary.candidates[0]
    assert (candidate.passed, candidate.samples, candidate.improved_questions) == (6, 6, 2)
    assert candidate.paired_sign_p == 0.5
    assert not candidate.significant_improvement
    assert candidate.confidence_lower == pytest.approx(0.0396772)
    assert candidate.confidence_upper == 1.0
    assert candidate.interval_method == "question_hoeffding"
    changed_effects = receipt.model_copy(deep=True)
    changed_effects.questions[0].tool_effects_mode = "live"
    assert trial_summary(changed_effects, link).status == "incomparable"
    repeated_text = receipt.model_copy(deep=True)
    for question in repeated_text.questions[3:]:
        question.turns[0]["question"] = repeated_text.questions[0].turns[0]["question"]
        question.turns[0]["expected_answer"] = "Different judging criteria for the same question"
    assert trial_summary(repeated_text, link).status == "incomparable"
    missing_contract = receipt.model_copy(deep=True)
    missing_contract.questions[0].candidate_attempts[0].judge_attempts[0].judge_contract = None
    unavailable = trial_summary(missing_contract, link)
    assert unavailable.status == "incomparable"
    assert unavailable.candidates == []
    significant_id = await EvaluationRunService.create_run(
        **{
            **args,
            "idempotency_key": uuid4().hex,
            "snapshot_questions": [
                EvaluationQuestionInput(
                    turns=[
                        {
                            "question": f"Independent question {i}",
                            "expected_answer": "Expected",
                        }
                    ]
                )
                for i in range(6)
            ],
        }
    )
    significant = await score_run(significant_id, contract, target_passes=True)
    positive = trial_summary(ProductRunReceipt.model_validate(significant, from_attributes=True), link)
    assert positive.question_count == 6
    assert positive.candidates[0].significant_improvement
    assert positive.candidates[0].paired_sign_p == 0.03125
    public = await eval_run_responses.evaluation_run_response(run)
    assert public.trial_summary == summary
    # Outside Agent Lab the first configuration is the baseline, reversing this comparison.
    with monkeypatch.context() as standalone:
        standalone.setattr(run, "source_evaluation", None)
        paired = (await eval_run_responses.evaluation_run_response(run)).trial_summary
    assert paired is not None and paired.status == "available"
    assert paired.candidates[1].regressed_questions == 2
    assert paired.candidates[1].paired_sign_p == candidate.paired_sign_p
    assert [attempt.request_overrides_sha256 for attempt in public.questions[0].candidate_attempts] == [
        request_overrides_digest(None),
        request_overrides_digest({"max_tokens": 1000}),
    ]
    assert all("request_overrides" not in attempt.model_dump() for attempt in public.questions[0].candidate_attempts)
    evidence = AgentLabPromotionEvidence(
        trials_per_question=3,
        session_id="trial-session",
        candidate_id="draft",
        message_id="message",
        source_agent_id=agent.id,
        baseline=product_scoring_receipt(receipt, candidate_position=1),
        validated=product_scoring_receipt(receipt, candidate_position=0),
    )
    assert len(evidence.validated.questions) == len(evidence.baseline.questions) == 6
    downstream = agent_lab_post_promotion._result(agent.id, configuration.fingerprint, evidence)
    assert (downstream.question_count, downstream.distinct_question_count, downstream.trials_per_question) == (6, 2, 3)
    await EvaluationRunService.rerun_candidate_attempt(
        run_id=run_id,
        source_attempt_id=run.questions[0].candidate_attempts[0].id,
        execution_principal=user,
        idempotency_key=uuid4().hex,
    )
    retried = await EvaluationRunService.get_run(run_id=run_id)
    assert retried is not None
    assert len(retried.questions) == 6
    assert trial_summary(ProductRunReceipt.model_validate(retried, from_attributes=True), link).status == "incomplete"
    assert len(evidence.validated.questions) == 6
