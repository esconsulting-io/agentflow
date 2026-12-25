"""Strict request contracts for creating a frozen evaluation matrix."""

from decimal import Decimal
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator

from agentflow_core.llm.model_registry import JsonSchemaModelId, SupportedModelId, get_model_spec
from agentflow_core.llm.reasoning import ReasoningConfig, ReasoningNotSupportedError, resolve_reasoning
from agentflow_core.models.candidate_config_overrides import EvaluationCandidateOverrides
from agentflow_core.utils.validation import is_exact_str


def exact_question_set_ids(value: list[str]) -> list[str]:
    """Saved question set ids: non-empty, unpadded and unique."""
    if any(not item or item != item.strip() for item in value):
        raise ValueError("question_set_ids must contain non-empty strings without surrounding whitespace")
    if len(set(value)) != len(value):
        raise ValueError("question_set_ids must not contain duplicates")
    return value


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
            "What this candidate changes about the agent: what it adds and removes of the agent's tools, skills, "
            "artifact types, knowledge bases and prompt blocks, unsaved skills and prompt blocks, and runtime settings "
            "other than model and reasoning. Nothing is saved to the agent. Omit to run the agent as configured."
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
    source_reuse: Literal["replay", "questions_and_judge"] = Field(
        default="replay",
        description=(
            "What source_run_id contributes. replay runs again with the agent configuration the source run captured, "
            "which the agent must still have. questions_and_judge takes only its questions and judge and runs the "
            "agent as it is now."
        ),
    )
    trials_per_question: int = Field(default=1, ge=1, le=5, strict=True)
    use_current_question_sets: bool = Field(default=False, strict=True)
    source_question_ids: list[StrictStr] | None = Field(
        default=None,
        min_length=1,
        description=(
            "Ids of source_run_id questions to run again, instead of all of them. A repeated trial's id selects its "
            "question. Requires source_run_id and the source run's own question snapshots."
        ),
    )
    question_set_ids: list[StrictStr] | None = Field(
        default=None,
        min_length=1,
        description="Saved question sets to run. Omit with source_run_id to reuse the source run's.",
    )
    agent_id: StrictStr
    candidates: list[EvaluationCandidateCreateRequest] = Field(..., min_length=1)
    acknowledged_tool_effects: list[StrictStr] = Field(
        default_factory=list,
        max_length=200,
        description=(
            "Exactly the tool names preflight lists in tool_effects_to_acknowledge: the added tools with effects "
            "when any question runs tools live. The run is refused otherwise."
        ),
    )
    judge: EvaluationJudgeCreateRequest | None = Field(
        default=None,
        description=(
            "The judge model and reasoning every judge attempt of this run uses, reruns included. "
            "Omit to reuse the source run's judge, or without source_run_id the evaluation judge agent's "
            "configured model and reasoning."
        ),
    )
    max_cost_usd: StrictStr | None = Field(
        default=None,
        pattern=r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,8})?$",
        description=(
            "Optional USD cap on this run's spend, candidate and judge calls and reruns included. Once settled spend "
            "reaches it the run makes no new candidate calls. Calls in progress finish and every completed attempt is "
            "still judged, which can take spend past the cap. "
            "A decimal string with at most eight fractional digits. Omit to rely on the monthly caps only."
        ),
    )

    @model_validator(mode="after")
    def validate_repetition_cap(self) -> Self:
        if self.trials_per_question > 1 and self.max_cost_usd is None:
            raise ValueError("Repeated evaluations require a positive run cap")
        return self

    @model_validator(mode="after")
    def validate_source_question_subset(self) -> Self:
        if self.source_question_ids is None:
            return self
        if self.source_run_id is None or self.use_current_question_sets:
            raise ValueError("source_question_ids requires source_run_id and the source run's question snapshots")
        if len(set(self.source_question_ids)) != len(self.source_question_ids):
            raise ValueError("source_question_ids must not contain duplicates")
        return self

    @model_validator(mode="after")
    def validate_source_reuse(self) -> Self:
        if self.source_reuse == "replay":
            return self
        if self.source_run_id is None:
            raise ValueError("source_reuse questions_and_judge requires source_run_id")
        if any(candidate.source_candidate_position is not None for candidate in self.candidates):
            raise ValueError("source_reuse questions_and_judge takes no source candidate configuration")
        return self

    @model_validator(mode="after")
    def validate_question_set_source(self) -> Self:
        if self.question_set_ids is None and self.source_run_id is None:
            raise ValueError("question_set_ids is required without source_run_id")
        return self

    @field_validator("question_set_ids")
    @classmethod
    def validate_question_set_ids(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else exact_question_set_ids(value)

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
