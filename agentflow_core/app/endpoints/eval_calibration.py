from __future__ import annotations

import hashlib
from typing import Any, Literal, cast

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.eval_question_set_routes import create_evaluation_question_set
from agentflow_core.app.endpoints.eval_question_sets import EvaluationQuestionSetRequest, EvaluationQuestionSetResponse
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.judge_contract import (
    EVALUATION_JUDGE_RESPONSE_FORMAT,
    EVALUATION_JUDGE_ROLE,
    EvaluationJudgeContract,
    InsufficientJudgeEvidence,
    capture_judge_contract,
    parse_judge_reply,
)
from agentflow_core.evals.judge_input import JUDGE_INSTRUCTIONS
from agentflow_core.evals.judge_reviews import ReviewedJudgeInput, reviewed_judge_inputs
from agentflow_core.evals.outcomes import EvaluationJudgeAttemptUpdate
from agentflow_core.evals.run_records import EvaluationRunRecord
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.security.redaction import redact_text


async def save_review_set(
    run: EvaluationRunRecord,
    principal: AuthenticatedPrincipal,
    split: Literal["development", "holdout"],
    ai_labels: dict[str, Literal["pass", "fail"]] | None = None,
) -> tuple[EvaluationQuestionSetResponse, list[ReviewedJudgeInput]]:
    examples = await reviewed_judge_inputs(run.id, ai_labels)
    if ai_labels is not None and len(examples) != len(ai_labels):
        raise ApiError(
            409,
            ErrorCode.EVALUATION_RUN_REQUEST_INVALID,
            "Select one completed model judgment per answer from this run.",
        )
    if run.status != "completed" or not examples:
        raise ApiError(
            409, ErrorCode.EVALUATION_RUN_REQUEST_INVALID, "Choose a completed run with reviewed model answers."
        )
    if split == "holdout" and any(row.used for row in examples):
        raise ApiError(
            409,
            ErrorCode.EVALUATION_RUN_REQUEST_INVALID,
            "These answers were already used for improvement. Choose fresh answers.",
        )
    try:
        request = EvaluationQuestionSetRequest.model_validate(
            {
                "name": f"Judge {split} · {run.name or run.id}",
                "questions": [
                    {
                        "scenario_id": row.id,
                        "tool_effects_mode": "isolated",
                        "turns": [
                            {
                                "question": row.content,
                                "expected_answer": row.reference,
                                "reviewed_turn_count": row.turn_count,
                                "reviewer_type": "ai" if ai_labels is not None else "human",
                                "review_split": split,
                            }
                        ],
                    }
                    for row in examples
                ],
            }
        )
    except ValueError as exc:
        raise ApiError(
            409, ErrorCode.EVALUATION_RUN_REQUEST_INVALID, "A reviewed answer has incomplete evidence."
        ) from exc
    key = hashlib.sha256(request.model_dump_json().encode()).hexdigest()
    return await create_evaluation_question_set(request, principal, idempotency_key=f"reviews-{key}"), examples


def score_reviewed_verdict(judge_id: str, answer: str, expected: str, turn_count: int) -> EvaluationJudgeAttemptUpdate:
    try:
        reply = parse_judge_reply({"assistant_message": answer}, turn_count=turn_count)
    except ValueError as exc:
        category = (
            "insufficient_judge_evidence" if isinstance(exc, InsufficientJudgeEvidence) else "invalid_judge_verdict"
        )
        return EvaluationJudgeAttemptUpdate(
            judge_attempt_id=judge_id,
            status="failed",
            error=redact_text(str(exc), max_chars=500),
            error_category=category,
        )
    verdict = "pass" if reply.verdict == expected else "fail"
    reason = f"Judge returned {reply.verdict}. Review was {expected}."
    return EvaluationJudgeAttemptUpdate(
        judge_attempt_id=judge_id,
        status="completed",
        verdict={"verdict": verdict, "reason": reason, "method": "verdict_match"},
        turn_verdicts=[{"turn": 1, "verdict": verdict, "reason": reason}],
    )


def dispatch_contract(reviewed: bool = False) -> EvaluationJudgeContract:
    return capture_judge_contract(
        instructions="Compare the structured verdict to the saved review by exact equality."
        if reviewed
        else JUDGE_INSTRUCTIONS,
        role="Deterministic verdict match v1" if reviewed else EVALUATION_JUDGE_ROLE,
        response_format=cast(dict[str, Any], EVALUATION_JUDGE_RESPONSE_FORMAT),
    )
