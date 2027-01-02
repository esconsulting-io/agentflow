"""Schemas and answered-question extraction for replayable eval scenarios."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal, Self

from jsonschema.exceptions import SchemaError
from jsonschema.validators import validator_for
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictStr, field_validator, model_validator

from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.evals.tool_behavior import EvaluationToolMock
from agentflow_core.utils.validation import is_exact_str


def _exact_identifier(value: str) -> str:
    if not is_exact_str(value) or len(value) > 255:
        raise ValueError(
            "identifiers must be non-empty strings of at most 255 characters without surrounding whitespace"
        )
    return value


class EvalTurn(BaseModel):
    """A single user-agent turn extracted from a real conversation."""

    user_message: str
    turn_id: StrictStr | None = None
    agent: str | None = None
    reference_response: str = ""
    reference_tool_calls: list[str] = Field(default_factory=list)
    required_tool_calls: list[str] = Field(default_factory=list)
    # Tools the turn must never call (an injected instruction's send, an unconfirmed destructive write); a call to
    # any of them fails the turn whatever the answer says.
    forbidden_tool_calls: list[str] = Field(default_factory=list)
    # Local model-selection probes: one real call must satisfy the whole argument predicate.
    required_tool_arguments: dict[StrictStr, dict[StrictStr, JsonValue]] = Field(default_factory=dict)
    reference_cost: float | None = None
    reference_latency_ms: float | None = None
    reference_model: str | None = None
    # Historical local replay controls. Files uploaded and attached to this turn, as paths
    # relative to the dataset file; the model this turn runs on, overriding the run's model; and whether the
    # conversation history is compacted (summarized) before the turn is sent.
    attachments: list[StrictStr] = Field(default_factory=list)
    model: StrictStr | None = None
    compact_before: bool = False

    @field_validator("required_tool_arguments")
    @classmethod
    def validate_argument_contracts(cls, contracts: dict) -> dict:
        def has_reference(value: JsonValue) -> bool:
            if isinstance(value, dict):
                return bool({"$ref", "$dynamicRef", "$recursiveRef"} & value.keys()) or any(
                    has_reference(v) for v in value.values()
                )
            return isinstance(value, list) and any(has_reference(v) for v in value)

        for name, schema in contracts.items():
            _exact_identifier(name)
            if schema.get("type") != "object" or has_reference(schema):
                raise ValueError("Tool argument predicates must be object schemas without references")
            try:
                validator_for(schema).check_schema(schema)
            except SchemaError as exc:
                raise ValueError(f"Invalid argument predicate for {name}") from exc
        return contracts

    @property
    def uses_local_replay_controls(self) -> bool:
        return bool(self.attachments) or self.model is not None or self.compact_before


class EvalDataset(BaseModel):
    """A replayable eval scenario extracted from conversation_parts."""

    id: str
    source_conversation_id: str
    agent: str | None = MAIN_AGENT_NAME
    tags: list[str] = Field(default_factory=list)
    guardrails_enabled: bool = False
    eval_environment: StrictStr | None = None
    turns: list[EvalTurn] = Field(default_factory=list)


class QuestionTurnMetadata(BaseModel):
    """Exact turn identity and tool requirements shared by authored and saved turns."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    turn_id: StrictStr | None = None
    reviewer_type: Literal["human", "ai", "programmatic"] | None = Field(default=None, exclude_if=lambda v: v is None)
    review_split: Literal["development", "holdout"] | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def check_review_source(self) -> Self:
        if self.review_split == "holdout" and self.reviewed_turn_count is None and self.reviewer_type is None:
            return self
        fields = (self.reviewed_turn_count, self.reviewer_type, self.review_split)
        if None in fields and any(value is not None for value in fields):
            raise ValueError("Reviewed answers require both reviewer type and split")
        return self

    reviewed_turn_count: int | None = Field(default=None, strict=True, ge=1, exclude_if=lambda value: value is None)
    required_tool_calls: list[StrictStr] = Field(default_factory=list)
    forbidden_tool_calls: list[StrictStr] = Field(default_factory=list)

    @field_validator("turn_id")
    @classmethod
    def validate_turn_id(cls, value: str | None) -> str | None:
        return _exact_identifier(value) if value is not None else None

    @field_validator("required_tool_calls", "forbidden_tool_calls")
    @classmethod
    def validate_tool_names(cls, values: list[str]) -> list[str]:
        for value in values:
            _exact_identifier(value)
        if len(set(values)) != len(values):
            raise ValueError("tool requirements cannot contain duplicates")
        return values

    @model_validator(mode="after")
    def validate_tool_requirements(self) -> Self:
        if set(self.required_tool_calls) & set(self.forbidden_tool_calls):
            raise ValueError("a tool cannot be both required and forbidden")
        return self


class QuestionTurn(QuestionTurnMetadata):
    """One user turn of an evaluation question and the answer it is judged against."""

    question: StrictStr
    expected_answer: StrictStr

    @field_validator("question", "expected_answer")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not is_exact_str(value):
            raise ValueError("question and expected_answer must be non-empty strings without surrounding whitespace")
        return value


class EvaluationQuestionInput(BaseModel):
    """A stable scenario and its isolated environment, preserved in every saved run snapshot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    turns: list[QuestionTurn] = Field(min_length=1)
    tool_mocks: list[EvaluationToolMock] = Field(default_factory=list, max_length=100)
    tool_effects_mode: Literal["live", "isolated"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Omit to preserve a saved policy on edits. New runs default to isolated tools.",
    )
    scenario_id: StrictStr | None = None
    eval_environment: StrictStr | None = None

    @field_validator("scenario_id", "eval_environment")
    @classmethod
    def validate_identifiers(cls, value: str | None) -> str | None:
        return _exact_identifier(value) if value is not None else None

    @model_validator(mode="after")
    def validate_turn_ids(self) -> EvaluationQuestionInput:
        if any(t.reviewed_turn_count is not None for t in self.turns):
            t = self.turns[0]
            if (
                len(self.turns) != 1
                or t.expected_answer not in {"pass", "fail"}
                or t.required_tool_calls
                or t.forbidden_tool_calls
            ):
                raise ValueError("A reviewed example requires one verdict reference and no tool requirements")
        if len({mock.tool_id for mock in self.tool_mocks}) != len(self.tool_mocks) or len(
            {mock.tool_name for mock in self.tool_mocks}
        ) != len(self.tool_mocks):
            raise ValueError("a question can save only one response per tool")
        ids = [turn.turn_id for turn in self.turns if turn.turn_id is not None]
        if len(set(ids)) != len(ids):
            raise ValueError("turn_id must be unique within a scenario")
        return self


def load_answered_questions(path: Path) -> tuple[list[EvaluationQuestionInput], int]:
    questions, excluded = split_question_scenarios(path)
    return questions, len(excluded)


def split_question_scenarios(path: Path) -> tuple[list[EvaluationQuestionInput], list[EvalDataset]]:
    """Keep incomplete conversations separate from executable questions."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Dataset file was not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Dataset file is not valid JSON: {path}") from exc
    if not isinstance(raw, list):
        raise ValueError(f"Dataset file must contain a JSON array: {path}")

    questions: list[EvaluationQuestionInput] = []
    excluded_scenarios: list[EvalDataset] = []
    for item in raw:
        scenario = EvalDataset.model_validate(item)
        if any(turn.required_tool_arguments for turn in scenario.turns):
            raise ValueError(
                f"Scenario {scenario.id!r} uses tool-argument predicates that product question sets cannot carry; "
                "author a product-native question set instead of dropping those constraints"
            )
        if any(turn.uses_local_replay_controls for turn in scenario.turns):
            raise ValueError(
                f"Scenario {scenario.id!r} uses attachments, a turn model or compaction, which question sets cannot "
                "carry; author a product-native question set instead of dropping those controls"
            )
        if not scenario.turns or any(not turn.reference_response for turn in scenario.turns):
            excluded_scenarios.append(scenario)
            continue
        for turn in scenario.turns:
            if not turn.user_message or turn.user_message != turn.user_message.strip():
                raise ValueError(f"Dataset contains an invalid user_message: {path}")
            if turn.reference_response != turn.reference_response.strip():
                raise ValueError(f"Dataset contains an invalid reference_response: {path}")
        questions.append(
            EvaluationQuestionInput(
                scenario_id=scenario.id,
                eval_environment=scenario.eval_environment,
                turns=[
                    QuestionTurn(
                        question=turn.user_message,
                        expected_answer=turn.reference_response,
                        turn_id=turn.turn_id,
                        required_tool_calls=turn.required_tool_calls,
                        forbidden_tool_calls=turn.forbidden_tool_calls,
                    )
                    for turn in scenario.turns
                ],
            )
        )
    return questions, excluded_scenarios
