"""Durable provenance for an evaluation improvement experiment."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from framework.evals.datasets import QuestionTurn
from framework.llm.model_registry import ReasoningConfig


class EvaluationLabSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    attempt_id: str
    question_id: str
    turns: list[QuestionTurn] = Field(min_length=1)
    eval_environment: str | None
    tool_mocks: list[dict[str, Any]] = Field(default_factory=list)
    judge_model_id: str
    judge_reasoning: ReasoningConfig
    judge_max_tokens: int = Field(ge=1)
    runtime_overrides: dict[str, Any]
    verdict: dict[str, Any] | None


class EvaluationLabRunLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    attempt_id: str
    session_id: str
    candidate_ids: list[str] = Field(min_length=1, max_length=2)
    scope: Literal["attempt", "question_set"]


class EvaluationLabRunReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    scope: Literal["attempt", "question_set"]
    candidate_ids: list[str]
