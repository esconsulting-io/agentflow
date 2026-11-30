"""Durable provenance for an evaluation improvement experiment."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from framework.evals.datasets import QuestionTurn
from framework.evals.judge_contract import EvaluationJudgeContract
from framework.evals.regression import ProductScoringReceipt
from framework.llm.reasoning import ReasoningConfig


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
    scope: Literal["attempt", "question_set"]
    candidate_ids: list[str]
    validation_question_set_ids: list[str] | None = None
    source_config_fingerprint: str | None = None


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
        if (
            len(self.validated.questions) % self.trials_per_question
            or self.baseline.run_id != self.validated.run_id
            or self.baseline.candidate_position == self.validated.candidate_position
            or self.baseline.configuration_fingerprint != self.validated.configuration_fingerprint
            or [(q.position, q.reference_sha256) for q in self.baseline.questions]
            != [(q.position, q.reference_sha256) for q in self.validated.questions]
        ):
            raise ValueError("Promotion requires the exact paired baseline and validated selection")
        return self
