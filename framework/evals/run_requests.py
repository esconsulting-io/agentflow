"""Strict request contracts for creating a frozen evaluation matrix."""

from decimal import Decimal
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator

from framework.llm.model_registry import JsonSchemaModelId, SupportedModelId, get_model_spec
from framework.llm.reasoning import ReasoningConfig, ReasoningNotSupportedError, resolve_reasoning
from framework.models.candidate_config_overrides import EvaluationCandidateOverrides
from framework.utils.validation import is_exact_str


class _EvaluationModelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_id: SupportedModelId
    reasoning: ReasoningConfig
    source_candidate_position: int | None = Field(default=None, strict=True, ge=0)

    @model_validator(mode="after")
    def validate_reasoning(self) -> Self:
        if self.reasoning.mode == "budget":
            raise ValueError("Evaluation models support reasoning effort, enabled, disabled, or default")
        try:
            resolve_reasoning(self.reasoning, get_model_spec(self.model_id))
        except ReasoningNotSupportedError as exc:
            raise ValueError(str(exc)) from exc
        return self


class EvaluationCandidateCreateRequest(_EvaluationModelRequest):
    """One candidate: the run's agent on a model and reasoning, optionally with configuration overrides."""

    label: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        pattern=r"^\S(.*\S)?$",
        description="Display name that tells this candidate apart in run reads, e.g. Baseline or Shorter prompt.",
    )
    overrides: EvaluationCandidateOverrides | None = Field(
        default=None,
        description=(
            "Configuration this candidate tests on top of the agent: runtime settings other than model and "
            "reasoning, a tool/skill/artifact selection from what the agent already has, added inline prompt "
            "blocks, and removals of composed prompt block IDs. Omit to run the agent as configured."
        ),
    )

    @model_validator(mode="after")
    def validate_overrides(self) -> Self:
        if self.overrides is None:
            return self
        if self.source_candidate_position is not None:
            raise ValueError("A candidate either reuses a source configuration or states overrides, not both")
        return self


class EvaluationJudgeCreateRequest(_EvaluationModelRequest):
    """The judge a run grades every candidate attempt with; its model must return strict JSON-schema output."""

    model_id: JsonSchemaModelId


class EvaluationRunCreateRequest(BaseModel):
    """One agent/model matrix evaluated against one or more saved question sets."""

    model_config = ConfigDict(extra="forbid")

    name: StrictStr | None = Field(default=None, min_length=1, max_length=160, pattern=r"\S")
    source_run_id: StrictStr | None = Field(
        default=None,
        min_length=1,
        pattern=r"^\S+$",
        description="Reuse source settings and questions; use_current_question_sets selects current questions.",
    )
    trials_per_question: int = Field(default=1, ge=1, le=5, strict=True)
    use_current_question_sets: bool = Field(default=False, strict=True)
    question_set_ids: list[StrictStr] = Field(..., min_length=1)
    agent_id: StrictStr
    candidates: list[EvaluationCandidateCreateRequest] = Field(..., min_length=1)
    judge: EvaluationJudgeCreateRequest | None = Field(
        default=None,
        description=(
            "The judge model and reasoning every judge attempt of this run uses, reruns included. "
            "Omit to use the evaluation judge agent's configured model and reasoning."
        ),
    )
    max_cost_usd: StrictStr | None = Field(
        default=None,
        pattern=r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,8})?$",
        description=(
            "Optional exact USD cap on every provider call this run makes, candidate and judge, including reruns. "
            "A decimal string with at most eight fractional digits. Omit to rely on the monthly caps only."
        ),
    )

    @model_validator(mode="after")
    def validate_repetition_cap(self) -> Self:
        if self.trials_per_question > 1 and self.max_cost_usd is None:
            raise ValueError("Repeated evaluations require a positive run cap")
        return self

    @field_validator("question_set_ids")
    @classmethod
    def validate_question_set_ids(cls, value: list[str]) -> list[str]:
        if any(not item or item != item.strip() for item in value):
            raise ValueError("question_set_ids must contain non-empty strings without surrounding whitespace")
        if len(set(value)) != len(value):
            raise ValueError("question_set_ids must not contain duplicates")
        return value

    @field_validator("agent_id")
    @classmethod
    def validate_agent_id(cls, value: str) -> str:
        if not is_exact_str(value):
            raise ValueError("agent_id must be a non-empty string without surrounding whitespace")
        return value

    @field_validator("max_cost_usd")
    @classmethod
    def validate_max_cost_usd(cls, value: str | None) -> str | None:
        if value is not None and Decimal(value) <= 0:
            raise ValueError("max_cost_usd must be greater than zero")
        return value

    @field_validator("candidates")
    @classmethod
    def validate_candidate_identities(
        cls, value: list[EvaluationCandidateCreateRequest]
    ) -> list[EvaluationCandidateCreateRequest]:
        # A candidate is a model with one exact reasoning configuration and overrides, so one
        # run can compare reasoning shapes and configurations of the same model.
        identities = {
            (
                candidate.model_id,
                candidate.reasoning.mode,
                candidate.reasoning.effort,
                candidate.reasoning.reasoning_budget_tokens,
                candidate.source_candidate_position,
                candidate.overrides.model_dump_json() if candidate.overrides is not None else None,
            )
            for candidate in value
        }
        if len(identities) != len(value):
            raise ValueError("candidates must not repeat the same model_id with the same reasoning and overrides")
        labels = [candidate.label for candidate in value if candidate.label is not None]
        if len(labels) != len(set(labels)):
            raise ValueError("candidate labels must be unique")
        return value
