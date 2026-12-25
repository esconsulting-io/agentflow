"""Durable provenance for an evaluation improvement experiment."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, TypeAdapter, model_validator

from agentflow_core.evals.datasets import QuestionTurn
from agentflow_core.evals.judge_contract import EvaluationJudgeContract
from agentflow_core.evals.regression import ProductScoringReceipt
from agentflow_core.evals.run_status import EvaluationRunStatus
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.models.candidate_config_overrides import RecordedSetup


class EvaluationLabSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    attempt_id: str
    question_id: str
    turns: list[QuestionTurn] = Field(min_length=1)
    eval_environment: str | None
    tool_mocks: list[dict[str, Any]] = Field(default_factory=list)
    tool_effects_mode: Literal["live", "isolated"] | None = Field(default=None, exclude_if=lambda value: value is None)
    judge_model_id: str
    judge_reasoning: ReasoningConfig
    judge_max_tokens: int = Field(ge=1)
    judge_contract: EvaluationJudgeContract | None = None
    runtime_overrides: dict[str, Any]
    request_overrides: dict[str, Any] = Field(default_factory=dict)
    verdict: dict[str, Any] | None
    source_config_fingerprint: str | None = None
    baseline_configuration_verified: bool = False
    setup: RecordedSetup | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The rows the evaluated candidate ran in place of its agent's saved ones; the session's baseline "
        "runs them and its drafts change them.",
    )


class EvaluationLabRunLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    attempt_id: str
    session_id: str
    candidate_ids: list[str] = Field(min_length=1, max_length=50)
    scope: Literal["attempt", "question_set"]
    baseline_candidate_position: int | None = Field(default=None, ge=0)
    validation_question_set_ids: list[str] | None = None
    source_config_fingerprint: str | None = None
    trials_per_question: int = Field(default=1, strict=True, ge=1, le=5)


class EvaluationLabRunReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    status: EvaluationRunStatus
    scope: Literal["attempt", "question_set"]
    candidate_ids: list[str]
    validation_question_set_ids: list[str] | None = None
    source_config_fingerprint: str | None = None


def _require_paired_selection(
    baseline: ProductScoringReceipt, validated: ProductScoringReceipt, trials_per_question: int
) -> None:
    if (
        len(validated.questions) % trials_per_question
        or baseline.run_id != validated.run_id
        or baseline.candidate_position == validated.candidate_position
        or baseline.configuration_fingerprint != validated.configuration_fingerprint
        or [(q.position, q.reference_sha256) for q in baseline.questions]
        != [(q.position, q.reference_sha256) for q in validated.questions]
    ):
        raise ValueError("Promotion requires the exact paired baseline and validated selection")


class AgentLabPromotionEvidence(BaseModel):
    """Exact validated selection, retained separately from mutable session/UI selections."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    trials_per_question: int = Field(default=1, strict=True, ge=1, le=5)
    session_id: str
    candidate_id: str
    message_id: str
    source_agent_id: str
    baseline: ProductScoringReceipt
    validated: ProductScoringReceipt

    @model_validator(mode="after")
    def exact_selection(self) -> "AgentLabPromotionEvidence":
        _require_paired_selection(self.baseline, self.validated, self.trials_per_question)
        return self


class EvaluationRunCandidateScore(BaseModel):
    """One run candidate's latest attempts and judge verdicts as they stood when a candidate was applied."""

    model_config = ConfigDict(extra="forbid")

    candidate_position: int = Field(ge=0)
    model_id: str | None
    reasoning: ReasoningConfig
    attempts: int = Field(ge=0, description="Latest attempts, one per question and trial.")
    completed_attempts: int = Field(ge=0)
    judged_attempts: int = Field(ge=0, description="Completed attempts whose latest judge returned a verdict.")
    passed_attempts: int = Field(ge=0)


class EvaluationRunApplyEvidence(BaseModel):
    """An evaluation-run candidate a human applied to the run's source agent, with the run's scores at that time.

    The scores are a record for review, not a gate: they may be partial, and any candidate may have failed.
    """

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    origin: Literal["evaluation_run"]
    run_id: str
    candidate_position: int = Field(ge=0)
    source_agent_id: str
    question_count: int = Field(ge=1)
    trials_per_question: int = Field(strict=True, ge=1, le=5)
    scores: list[EvaluationRunCandidateScore] = Field(min_length=1)


def source_change_validation(evidence: AgentLabPromotionEvidence | EvaluationRunApplyEvidence) -> dict[str, Any]:
    """The run, candidate position, question count and trials per question a source change was selected from."""
    if isinstance(evidence, EvaluationRunApplyEvidence):
        run_id, position, question_count = evidence.run_id, evidence.candidate_position, evidence.question_count
    else:
        run_id, position = evidence.validated.run_id, evidence.validated.candidate_position
        question_count = len(evidence.validated.questions)
    return {
        "validation_run_id": run_id,
        "validation_candidate_position": position,
        "validation_question_count": question_count,
        "validation_trials_per_question": evidence.trials_per_question,
    }


def _evidence_origin(value: Any) -> str:
    if isinstance(value, dict):
        return "evaluation_run" if value.get("origin") == "evaluation_run" else "agent_lab"
    return "evaluation_run" if isinstance(value, EvaluationRunApplyEvidence) else "agent_lab"


SourceChangeEvidence = Annotated[
    Annotated[AgentLabPromotionEvidence, Tag("agent_lab")]
    | Annotated[EvaluationRunApplyEvidence, Tag("evaluation_run")],
    Discriminator(_evidence_origin),
]
SOURCE_CHANGE_EVIDENCE: TypeAdapter[AgentLabPromotionEvidence | EvaluationRunApplyEvidence] = TypeAdapter(
    SourceChangeEvidence
)
