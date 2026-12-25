"""Exact native decision contracts; probabilities retain their provider meaning."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter, field_validator, model_validator

from agentflow_core.execution.completion_callback import validate_callback_url

Identifier = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]
Text = Annotated[str, Field(strict=True, min_length=1)]
RequestId = Annotated[
    str, Field(strict=True, pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
]
Probability = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]


class DecisionModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PredicateQuestion(DecisionModel):
    type: Literal["noul"]
    instructions: Text


class ChoiceQuestion(DecisionModel):
    type: Literal["choice"]
    instructions: Text
    criteria: dict[Identifier, Text] = Field(min_length=2, max_length=128)


class ScoreQuestion(DecisionModel):
    type: Literal["score"]
    instructions: Text
    criteria: list[Text] = Field(min_length=2, max_length=10)


DecisionQuestion = Annotated[PredicateQuestion | ChoiceQuestion | ScoreQuestion, Field(discriminator="type")]


class DecisionItem(DecisionModel):
    id: Text = Field(max_length=128)
    state: Text = Field(max_length=262144)


class DecisionRequest(DecisionModel):
    items: list[DecisionItem] = Field(min_length=1, max_length=1000)
    questions: dict[Identifier, DecisionQuestion] = Field(min_length=1, max_length=64)
    model: Text | None = None
    max_concurrent: int = Field(default=10, strict=True, ge=1, le=20)

    @model_validator(mode="after")
    def unique_items(self):
        if len({item.id for item in self.items}) != len(self.items):
            raise ValueError("Decision item IDs must be unique")
        return self


class DecisionCallback(DecisionModel):
    url: Text
    secret: SecretStr = Field(min_length=32)

    @field_validator("url")
    @classmethod
    def valid_url(cls, value: str) -> str:

        if value != value.strip():
            raise ValueError("Callback URL must not contain surrounding whitespace")
        validate_callback_url(value)
        return value


class DecisionSubmission(DecisionRequest):
    request_id: RequestId
    blocking: bool = Field(default=True, strict=True)
    callback: DecisionCallback | None = None


class PredicateAnswer(DecisionModel):
    type: Literal["noul"]
    noul: Probability
    confidence: Probability | None = None


class ChoiceAnswer(DecisionModel):
    type: Literal["choice"]
    choice: Identifier
    probabilities: dict[Identifier, Probability]
    confidence: Probability | None = None


class ScoreAnswer(DecisionModel):
    type: Literal["score"]
    legend: dict[str, Text]
    score: float = Field(strict=True, ge=0, allow_inf_nan=False)
    probabilities: dict[str, Probability]
    confidence: Probability | None = None


class RefusalAnswer(DecisionModel):
    type: Literal["refusal"]


DecisionAnswer = Annotated[PredicateAnswer | ChoiceAnswer | ScoreAnswer | RefusalAnswer, Field(discriminator="type")]


class DecisionResult(DecisionModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    id: str
    status: Literal["succeeded", "refused", "failed", "submission_unknown", "cancelled"]
    answers: dict[str, DecisionAnswer] = Field(default_factory=dict)
    model: str | None = None
    provider_request_id: str | None = None
    cost_usd: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    error: str | None = None
    retryable: bool = False


class DecisionItemProgress(DecisionModel):
    id: str
    status: Literal["pending", "processing", "succeeded", "refused", "failed", "submission_unknown", "cancelled"]


class DecisionProgress(DecisionModel):
    total: int
    pending: int
    processing: int
    succeeded: int
    refused: int
    failed: int
    submission_unknown: int
    cancelled: int
    items: list[DecisionItemProgress]


class DecisionResponse(DecisionModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    id: str
    status: Literal["queued", "processing", "completed", "failed", "cancelled", "submission_unknown"]
    model: str | None
    questions: dict[Identifier, DecisionQuestion]
    results: list[DecisionResult]
    progress: DecisionProgress
    error: str | None = None


_DICT_STR_DECISION_ANSWER_ADAPTER = TypeAdapter(dict[str, DecisionAnswer])


def validate_answers(payload: object, questions: dict[str, DecisionQuestion]) -> dict[str, DecisionAnswer]:
    """Refuse absent questions, invalid options and broken distributions without repairing them."""

    answers = _DICT_STR_DECISION_ANSWER_ADAPTER.validate_python(payload)
    if set(answers) != set(questions):
        raise ValueError("Decision response must answer exactly the submitted questions")
    for name, answer in answers.items():
        question = questions[name]
        if isinstance(answer, RefusalAnswer):
            continue
        if answer.type != question.type:
            raise ValueError(f"Decision answer type differs for {name!r}")
        if (
            isinstance(question, ChoiceQuestion)
            and isinstance(answer, ChoiceAnswer)
            and (answer.choice not in question.criteria or set(answer.probabilities) != set(question.criteria))
        ):
            raise ValueError(f"Decision options differ for {name!r}")
        if (
            isinstance(question, ScoreQuestion)
            and isinstance(answer, ScoreAnswer)
            and (
                answer.legend != {str(index): label for index, label in enumerate(question.criteria)}
                or answer.score > len(question.criteria) - 1
                or set(answer.probabilities) != {str(index) for index in range(len(question.criteria))}
            )
        ):
            raise ValueError(f"Decision rubric differs for {name!r}")
        if isinstance(answer, (ChoiceAnswer, ScoreAnswer)) and abs(sum(answer.probabilities.values()) - 1) > 0.0001:
            raise ValueError(f"Decision probabilities do not sum to one for {name!r}")
    return answers


class DecisionRetry(DecisionModel):
    request_id: RequestId
    item_ids: list[Text] = Field(min_length=1, max_length=1000)
    blocking: bool = Field(default=True, strict=True)
    callback: DecisionCallback | None = None
