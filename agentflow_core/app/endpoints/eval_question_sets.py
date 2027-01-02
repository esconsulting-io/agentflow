"""Request and response shapes for reusable evaluation question sets."""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, field_validator, model_validator

from agentflow_core.agent_lab.evaluation_dataset_sources import DatasetQuestionSource
from agentflow_core.agent_request_options import AGENT_REQUEST_MESSAGE_MAX_CHARS
from agentflow_core.evals.datasets import EvaluationQuestionInput, QuestionTurn, QuestionTurnMetadata
from agentflow_core.evals.dispatcher import eval_environment_live_tools, eval_environment_mocked_tools
from agentflow_core.evals.environment_registry import eval_environment_registry
from agentflow_core.evals.question_set_persistence import EvaluationQuestionSetInput
from agentflow_core.evals.question_sets import PackagedEvaluationQuestionSet
from agentflow_core.evals.run_records import EvaluationQuestionSetRecord
from agentflow_core.utils.validation import is_exact_str


class EvaluationQuestionTurn(QuestionTurn):
    """One user turn of an evaluation question and the answer it should be judged against."""

    model_config = ConfigDict(extra="forbid")

    question: StrictStr
    expected_answer: StrictStr

    @field_validator("question", "expected_answer")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not is_exact_str(value):
            raise ValueError("question and expected_answer must be non-empty strings without surrounding whitespace")
        if len(value) > AGENT_REQUEST_MESSAGE_MAX_CHARS:
            raise ValueError(f"question and expected_answer cannot exceed {AGENT_REQUEST_MESSAGE_MAX_CHARS} characters")
        return value


class EvaluationSavedQuestionTurn(QuestionTurnMetadata):
    """Read stored references faithfully; historical absence is not a newly authored answer."""

    question: StrictStr
    expected_answer: StrictStr | None

    @field_validator("question")
    @classmethod
    def validate_question(cls, value: str) -> str:
        return EvaluationQuestionTurn.validate_text(value)

    @field_validator("expected_answer")
    @classmethod
    def validate_expected_answer(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return value
        return EvaluationQuestionTurn.validate_text(value)


class EvaluationQuestionSetQuestionResponse(EvaluationQuestionInput):
    """Saved case data remains readable even when its environment is not registered."""

    model_config = ConfigDict(extra="forbid")

    turns: list[EvaluationQuestionTurn] = Field(..., min_length=1)

    @model_validator(mode="after")
    def require_saved_policy_identity(self) -> EvaluationQuestionSetQuestionResponse:
        if self.tool_effects_mode == "isolated" and self.scenario_id is None:
            raise ValueError("Isolated questions require a stable scenario_id")
        return self


class EvaluationQuestionCreateRequest(EvaluationQuestionSetQuestionResponse):
    """New cases may only reference registered environments."""

    @field_validator("eval_environment")
    @classmethod
    def validate_eval_environment(cls, value: str | None) -> str | None:
        if value is not None:
            eval_environment_registry.require(value)
        return value


class IncompleteQuestion(BaseModel):
    scenario_id: str
    eval_environment: str | None
    turns: list[EvaluationSavedQuestionTurn]


class EvaluationQuestionSetResponse(BaseModel):
    holdout_set_id: str | None = None
    id: str
    name: str
    source: Literal["packaged", "user"]
    owner_user_id: str | None = Field(
        description="Canonical principal ID of the tenant member who created the set; null for packaged sets."
    )
    eval_environment: str | None
    mocked_tools: list[str] = Field(description="Exact tool names answered by eval_environment data.")
    live_tools: list[str] | None = Field(
        description=(
            "Unmocked tools and sub-agents eval_environment lets execute live; every other unmocked call is refused. "
            "Null when the set has no eval_environment or the environment declares no allowlist, in which case "
            "every unmocked tool executes live."
        )
    )
    created_at: datetime | None
    updated_at: datetime | None
    questions: list[EvaluationQuestionSetQuestionResponse]
    question_item_ids: list[str] | None = Field(
        description="Persisted item IDs in question order. Null for packaged sets."
    )
    incomplete_questions: list[IncompleteQuestion] = Field(default_factory=list)
    excluded_scenario_count: int = Field(
        description="Source scenarios left out because a turn of theirs has no expected answer.",
    )


class EvaluationQuestionSetListResponse(BaseModel):
    question_sets: list[EvaluationQuestionSetResponse]
    total: int
    limit: int
    offset: int
    has_more: bool
    next_cursor: str | None = Field(default=None, description="Continue the listing; null on the last page.")
    supports_idempotent_create: bool = Field(
        default=True, description="Clients can send Idempotency-Key when creating a question set."
    )


class EvaluationQuestionSetPageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[EvaluationQuestionSetResponse]
    next_cursor: str | None


class EvaluationQuestionSetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StrictStr
    questions: list[EvaluationQuestionSetQuestionResponse] = Field(..., min_length=1)
    eval_environment: StrictStr | None = None

    @field_validator("questions")
    @classmethod
    def validate_scenario_ids(
        cls, questions: list[EvaluationQuestionSetQuestionResponse]
    ) -> list[EvaluationQuestionSetQuestionResponse]:
        ids = [question.scenario_id for question in questions if question.scenario_id is not None]
        if len(set(ids)) != len(ids):
            raise ValueError("scenario_id must be unique within a question set")
        return questions

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not is_exact_str(value):
            raise ValueError("name must be a non-empty string without surrounding whitespace")
        if len(value) > 255:
            raise ValueError("name cannot exceed 255 characters")
        return value


_QUESTION_SET_REVISION = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?"
)


def _question_set_revision(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _QUESTION_SET_REVISION.fullmatch(value):
        raise ValueError("expected_updated_at must be an ISO datetime")
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError("expected_updated_at must be a representable ISO datetime") from exc


class EvaluationQuestionSetReplaceRequest(EvaluationQuestionSetRequest):
    questions: list[EvaluationQuestionCreateRequest] = Field(..., min_length=1)
    expected_updated_at: datetime | None = None

    @field_validator("eval_environment")
    @classmethod
    def validate_eval_environment(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if eval_environment_registry.get(value) is None:
            raise ValueError(f"Unknown eval environment: {value}")
        return value

    _parse_revision = field_validator("expected_updated_at", mode="before")(_question_set_revision)


class EvaluationQuestionSetItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_updated_at: datetime
    create: StrictBool
    question: EvaluationQuestionSetQuestionResponse
    source: DatasetQuestionSource | None = None

    _parse_revision = field_validator("expected_updated_at", mode="before")(_question_set_revision)


def evaluation_question_set_response(
    question_set: EvaluationQuestionSetRecord | PackagedEvaluationQuestionSet,
) -> EvaluationQuestionSetResponse:
    environment = cast(str | None, question_set.eval_environment)
    mocked_tools = []
    live_tools = None
    if environment is not None:
        if eval_environment_registry.get(environment) is None:
            live_tools = []
        else:
            mocked_tools = eval_environment_mocked_tools(environment)
            live_tools = eval_environment_live_tools(environment)
    if isinstance(question_set, PackagedEvaluationQuestionSet):
        return EvaluationQuestionSetResponse(
            id=cast(str, question_set.id),
            name=cast(str, question_set.name),
            source="packaged",
            owner_user_id=None,
            eval_environment=environment,
            mocked_tools=mocked_tools,
            live_tools=live_tools,
            created_at=None,
            updated_at=None,
            question_item_ids=None,
            questions=[EvaluationQuestionSetQuestionResponse(**item.model_dump()) for item in question_set.questions],
            excluded_scenario_count=question_set.excluded_scenario_count,
            incomplete_questions=[
                IncompleteQuestion(
                    scenario_id=scenario.id,
                    eval_environment=scenario.eval_environment,
                    turns=[
                        EvaluationSavedQuestionTurn(
                            question=turn.user_message,
                            expected_answer=turn.reference_response,
                            turn_id=turn.turn_id,
                            required_tool_calls=turn.required_tool_calls,
                            forbidden_tool_calls=turn.forbidden_tool_calls,
                        )
                        for turn in scenario.turns
                    ],
                )
                for scenario in question_set.excluded_scenarios
                if scenario.turns
            ],
        )
    mocked_tools = sorted(
        set(mocked_tools) | {mock["tool_name"] for item in question_set.questions for mock in item.tool_mocks}
    )
    return EvaluationQuestionSetResponse(
        id=cast(str, question_set.id),
        name=cast(str, question_set.name),
        source="user",
        holdout_set_id=question_set.holdout_set_id,
        owner_user_id=cast(str | None, question_set.owner_user_id),
        eval_environment=environment,
        mocked_tools=mocked_tools,
        live_tools=live_tools,
        created_at=cast(datetime | None, question_set.created_at),
        updated_at=cast(datetime | None, question_set.updated_at),
        question_item_ids=[item.id for item in question_set.questions],
        questions=[
            EvaluationQuestionSetQuestionResponse(
                turns=item.turns,
                scenario_id=item.scenario_id,
                eval_environment=item.eval_environment,
                tool_mocks=item.tool_mocks,
                tool_effects_mode=item.tool_effects_mode,
            )
            for item in question_set.questions
        ],
        excluded_scenario_count=0,
    )


def question_set_input(request: EvaluationQuestionSetRequest) -> EvaluationQuestionSetInput:
    return EvaluationQuestionSetInput(
        name=request.name,
        questions=[EvaluationQuestionInput(**item.model_dump()) for item in request.questions],
        eval_environment=request.eval_environment,
    )
