"""Strict persisted state for opt-in parent review of background sub-agent completion."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, model_validator

CompletionMode = Literal["automatic", "parent_review"]
REVIEW_METADATA_KEY = "completion_review"
REVIEW_TIMEOUT_SECONDS = 300

_ExactId = Annotated[str, StringConstraints(min_length=1, max_length=255, pattern=r"^\S(?:.*\S)?$")]


def _exact_version(value: object) -> object:
    if type(value) is not int:
        raise ValueError("Completion review version must be the integer 1")
    return value


_ReviewVersion = Annotated[Literal[1], BeforeValidator(_exact_version)]


class _ReviewContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class CompletionReviewState(_ReviewContract):
    version: _ReviewVersion
    phase: Literal["working", "awaiting_review", "revision_pending", "accepted", "expired"]
    execution_deadline: AwareDatetime
    review_deadline: AwareDatetime | None = None
    input_revision: Annotated[int, Field(ge=0)] = 0
    proposal_revision: Annotated[int, Field(ge=0)] | None = None
    proposal_part_id: _ExactId | None = None
    proposal_outbox_id: _ExactId | None = None
    decision_part_id: _ExactId | None = None
    latest_input_part_id: _ExactId | None = None

    @model_validator(mode="after")
    def validate_proposal(self) -> Self:
        if self.phase in {"awaiting_review", "accepted"} and (
            self.proposal_part_id is None
            or self.proposal_outbox_id is None
            or self.proposal_revision != self.input_revision
        ):
            raise ValueError("Review proposal must identify the current input revision")
        if self.phase == "accepted" and self.decision_part_id is None:
            raise ValueError("Accepted review requires its durable decision identity")
        if self.phase in {"awaiting_review", "accepted"} and self.review_deadline is None:
            raise ValueError("Review state requires its fixed deadline")
        if self.review_deadline is not None and self.review_deadline > self.execution_deadline:
            raise ValueError("Review deadline exceeds execution deadline")
        return self


class ReviewCaller(_ReviewContract):
    user_id: _ExactId
    tenant_id: _ExactId
    agent_id: _ExactId
    conversation_id: _ExactId
    calling_agent_call_id: _ExactId
    root_call_id: _ExactId
    scope_partition_key: _ExactId | None


class ReviewDecision(_ReviewContract):
    proposal_part_id: _ExactId
    disposition: Literal["accept", "revise"]


class CompletionReviewError(ValueError):
    """An exact completion-review precondition was not satisfied."""


class CompletionReviewTimeoutError(CompletionReviewError):
    """The fixed review or original execution deadline elapsed."""

    error_type = "COMPLETION_REVIEW_TIMEOUT"
    is_retryable = False


class CompletionReviewBudgetExhausted(CompletionReviewError):
    """The original turn budget ended before the parent accepted a proposal."""

    error_type = "COMPLETION_REVIEW_BUDGET_EXHAUSTED"
    is_retryable = False


class CompletionReviewStaleDecision(CompletionReviewError):
    """The requested proposal is no longer the current actionable proposal."""

    def __init__(self, current_state: CompletionReviewState):
        super().__init__("Decision does not identify the current proposal")
        self.current_state = current_state


class CompletionReviewNotReady(CompletionReviewError):
    """Owned input or child obligations must be consumed before proposing or accepting."""
