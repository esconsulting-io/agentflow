"""Strict contracts for conversational goals.

Goal mode is a control plane over a conversation, not prompt-only metadata.
The models in this module intentionally reject loose or partially-normalized
payloads so runtime, UI, and durable workflow continuations share one exact shape.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Annotated, Any, Literal, TypeAlias, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from framework.goals.budget_context import GOAL_BUDGET_CONTEXT_METADATA_KEY
from framework.goals.knowledge_base_context import GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY
from framework.utils.datetime_utils import utc_now_naive

JsonObject: TypeAlias = Annotated[dict[str, Any], Field(strict=True)]
StrictPositiveInt: TypeAlias = Annotated[int, Field(strict=True, ge=1)]
StrictNonNegativeInt: TypeAlias = Annotated[int, Field(strict=True, ge=0)]
StrictBool: TypeAlias = Annotated[bool, Field(strict=True)]

GoalRunStatus: TypeAlias = Literal["in_progress", "waiting", "blocked", "paused", "completed", "cancelled"]
GoalCriterionStatus: TypeAlias = Literal["pending", "in_progress", "satisfied", "failed", "skipped"]
GoalContinuationStatus: TypeAlias = Literal["active", "completed", "cancelled", "failed"]
GoalContinuationWaitKind: TypeAlias = Literal["delay", "wait_until", "wait_for_any", "system_recheck"]
GoalEventType: TypeAlias = Literal[
    "created",
    "checkpointed",
    "paused",
    "resumed",
    "reopened",
    "archived",
    "criteria_updated",
    "details_updated",
    "journal_updated",
    "continuation_started",
    "continuation_closed",
    "continuation_requested",
    "continuation_ignored",
    "drift_flagged",
]
GoalActorType: TypeAlias = Literal["user", "agent", "system", "workflow"]
GoalCheckpointOutcome: TypeAlias = Literal["continue", "ask_user", "wait", "block", "complete", "cancel"]
GoalAttentionMarkerKind: TypeAlias = Literal["needs_approval", "needs_reply", "needs_review"]
GoalEvidenceSourceType: TypeAlias = Literal[
    "conversation_part",
    "tool_result",
    "workflow_event",
    "external_system",
    "user_confirmation",
    "system_check",
]
GoalTurnReviewEvidenceSourceType: TypeAlias = Literal["conversation_part", "tool_result", "workflow_event"]

GOAL_ACTIVE_STATUS_VALUES = ("in_progress", "waiting", "blocked")
GOAL_OPEN_STATUS_VALUES = (*GOAL_ACTIVE_STATUS_VALUES, "paused")
GOAL_TERMINAL_STATUS_VALUES = ("completed", "cancelled")
GOAL_STATUS_VALUES = (*GOAL_OPEN_STATUS_VALUES, *GOAL_TERMINAL_STATUS_VALUES)
GOAL_ACTOR_TYPE_VALUES = get_args(GoalActorType)
GOAL_ATTENTION_MARKER_KIND_VALUES = get_args(GoalAttentionMarkerKind)
GOAL_CHECKPOINT_OUTCOME_VALUES = get_args(GoalCheckpointOutcome)
GOAL_CONTINUATION_STATUS_VALUES = get_args(GoalContinuationStatus)
GOAL_CONTINUATION_WAIT_KIND_VALUES = get_args(GoalContinuationWaitKind)
GOAL_CRITERION_STATUS_VALUES = get_args(GoalCriterionStatus)
GOAL_EVENT_TYPE_VALUES = get_args(GoalEventType)
GOAL_ACTIVE_CONTINUATION_STATUS_VALUES = ("active",)
GOAL_OPEN_STATUSES = frozenset(GOAL_OPEN_STATUS_VALUES)
GOAL_ACTIVE_STATUSES = frozenset(GOAL_ACTIVE_STATUS_VALUES)
GOAL_TERMINAL_STATUSES = frozenset(GOAL_TERMINAL_STATUS_VALUES)
GOAL_STATUSES = frozenset(GOAL_STATUS_VALUES)
GOAL_CRITERION_TERMINAL_SUCCESS_STATUSES = frozenset({"satisfied", "skipped"})
GOAL_CHECKPOINT_OUTCOMES = frozenset(GOAL_CHECKPOINT_OUTCOME_VALUES)
GOAL_CHECKPOINT_OUTCOME_DEFAULT_STATUSES: dict[GoalCheckpointOutcome, GoalRunStatus] = {
    "continue": "in_progress",
    "ask_user": "waiting",
    "wait": "waiting",
    "block": "blocked",
    "complete": "completed",
    "cancel": "cancelled",
}
GOAL_CHECKPOINT_OUTCOMES_REQUIRING_STATUS_MESSAGE = frozenset({"ask_user", "wait", "block", "cancel"})

OBJECTIVE_MAX_CHARS = 4000
CRITERION_TITLE_MAX_CHARS = 500
SUMMARY_MAX_CHARS = 4000
SHORT_TEXT_MAX_CHARS = 500
GOAL_JOURNAL_MAX_CHARS = 8000


class GoalContractError(ValueError):
    """Raised when a goal payload violates the domain contract."""


class _StrictGoalModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("metadata", "extra_metadata", "payload", "expected_event", mode="before", check_fields=False)
    @classmethod
    def _validate_json_object_fields(cls, value: Any, info) -> dict[str, Any]:
        return _json_object(value, info.field_name)


def _validate_canonical_string(value: str, field_name: str, *, max_chars: int | None = None) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    if not value:
        raise ValueError(f"{field_name} cannot be empty")
    if value != value.strip():
        raise ValueError(f"{field_name} cannot include leading or trailing whitespace")
    if max_chars is not None and len(value) > max_chars:
        raise ValueError(f"{field_name} cannot exceed {max_chars} characters")
    return value


def _validate_optional_canonical_string(
    value: str | None,
    field_name: str,
    *,
    max_chars: int | None = None,
) -> str | None:
    if value is None:
        return None
    return _validate_canonical_string(value, field_name, max_chars=max_chars)


def _validate_future_utc_naive(value: datetime | None, field_name: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        raise ValueError(f"{field_name} must be UTC-naive without timezone info")
    if value <= utc_now_naive():
        raise ValueError(f"{field_name} must be in the future")
    return value


def _require_attributable_actor(actor_type: GoalActorType, actor_id: str | None) -> None:
    if actor_type != "system" and actor_id is None:
        raise ValueError("actor_id is required unless actor_type is system")


def _json_object(value: Mapping[str, Any], field_name: str) -> dict[str, Any]:
    if value is None:
        raise ValueError(f"{field_name} must be a JSON object")
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be a JSON object")
    for key, nested_value in value.items():
        if not isinstance(key, str):
            raise ValueError(f"{field_name} keys must be strings")
        _validate_json_value(nested_value, f"{field_name}.{key}")
    return dict(value)


def _validate_json_value(value: Any, field_name: str) -> None:
    if value is None or isinstance(value, str | int | float | bool):
        return
    if isinstance(value, dict):
        _json_object(value, field_name)
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_json_value(item, f"{field_name}[{index}]")
        return
    raise ValueError(f"{field_name} must be JSON serializable")


def goal_status_for_checkpoint(checkpoint: GoalCheckpoint) -> GoalRunStatus:
    """Return the lifecycle status implied by a checkpoint outcome."""
    return GOAL_CHECKPOINT_OUTCOME_DEFAULT_STATUSES[checkpoint.outcome]


class GoalEvidence(_StrictGoalModel):
    """Evidence for a criterion update or goal-level status transition."""

    source_type: GoalEvidenceSourceType
    summary: str = Field(min_length=1, max_length=SUMMARY_MAX_CHARS)
    source_id: str = Field(min_length=1, max_length=SHORT_TEXT_MAX_CHARS)
    metadata: JsonObject = Field(default_factory=dict)

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, value: str) -> str:
        return _validate_canonical_string(value, "evidence.summary", max_chars=SUMMARY_MAX_CHARS)

    @field_validator("source_id")
    @classmethod
    def _validate_source_id(cls, value: str) -> str:
        return _validate_canonical_string(value, "evidence.source_id", max_chars=SHORT_TEXT_MAX_CHARS)


class GoalTurnReviewEvidence(_StrictGoalModel):
    """One persisted source cited by an advisory goal review."""

    source_type: GoalTurnReviewEvidenceSourceType
    source_id: str = Field(min_length=1, max_length=255)

    @field_validator("source_id")
    @classmethod
    def _validate_source_id(cls, value: str) -> str:
        return _validate_canonical_string(value, "review_evidence.source_id", max_chars=255)


class GoalTurnReviewFinding(_StrictGoalModel):
    """A validated advisory finding persisted with a drift flag."""

    inconsistency: str = Field(min_length=1, max_length=1000)
    recommendation: str = Field(min_length=1, max_length=1000)
    evidence: list[GoalTurnReviewEvidence] = Field(min_length=1, max_length=5)

    @field_validator("inconsistency", "recommendation")
    @classmethod
    def _validate_text(cls, value: str, info: Any) -> str:
        return _validate_canonical_string(value, info.field_name, max_chars=1000)


class GoalCriterionDraft(_StrictGoalModel):
    """Criterion supplied when a goal is created."""

    title: str = Field(min_length=1, max_length=CRITERION_TITLE_MAX_CHARS)
    metadata: JsonObject = Field(default_factory=dict)

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str) -> str:
        return _validate_canonical_string(value, "criterion.title", max_chars=CRITERION_TITLE_MAX_CHARS)


class GoalCriterionUpdate(_StrictGoalModel):
    """One criterion update within a checkpoint."""

    criterion_id: str = Field(min_length=1, max_length=255)
    status: GoalCriterionStatus | None = None
    note: str | None = Field(default=None, max_length=SUMMARY_MAX_CHARS)
    evidence: list[GoalEvidence] = Field(default_factory=list, max_length=20)
    metadata: JsonObject = Field(default_factory=dict)

    @field_validator("criterion_id")
    @classmethod
    def _validate_criterion_id(cls, value: str) -> str:
        return _validate_canonical_string(value, "criterion_id", max_chars=255)

    @field_validator("note")
    @classmethod
    def _validate_note(cls, value: str | None) -> str | None:
        return _validate_optional_canonical_string(value, "criterion.note", max_chars=SUMMARY_MAX_CHARS)

    @model_validator(mode="after")
    def _require_meaningful_update(self) -> GoalCriterionUpdate:
        if self.status is None and self.note is None and not self.evidence and not self.metadata:
            raise ValueError("criterion update must include status, note, evidence, or metadata")
        if self.status in {"satisfied", "failed"} and not self.evidence:
            raise ValueError("satisfied or failed criterion updates require completion-grade evidence")
        return self


class GoalCreate(_StrictGoalModel):
    """Input contract for creating a goal run."""

    conversation_id: str = Field(min_length=1, max_length=255)
    objective: str = Field(min_length=1, max_length=OBJECTIVE_MAX_CHARS)
    created_by_user_id: str | None = Field(default=None, max_length=255)
    actor_type: GoalActorType
    actor_id: str | None = Field(max_length=255)
    deadline_at: datetime | None = None
    criteria: list[GoalCriterionDraft] = Field(default_factory=list, max_length=50)
    metadata: JsonObject = Field(default_factory=dict)

    @field_validator("conversation_id")
    @classmethod
    def _validate_conversation_id(cls, value: str) -> str:
        return _validate_canonical_string(value, "conversation_id", max_chars=255)

    @field_validator("objective")
    @classmethod
    def _validate_objective(cls, value: str) -> str:
        return _validate_canonical_string(value, "objective", max_chars=OBJECTIVE_MAX_CHARS)

    @field_validator("created_by_user_id", "actor_id")
    @classmethod
    def _validate_optional_ids(cls, value: str | None, info) -> str | None:
        return _validate_optional_canonical_string(value, info.field_name, max_chars=255)

    @field_validator("deadline_at")
    @classmethod
    def _validate_deadline_at(cls, value: datetime | None) -> datetime | None:
        return _validate_future_utc_naive(value, "deadline_at")

    @model_validator(mode="after")
    def _require_attributable_actor(self) -> GoalCreate:
        _require_attributable_actor(self.actor_type, self.actor_id)
        return self


class GoalDetailsUpdate(_StrictGoalModel):
    """Update the goal definition without changing lifecycle status."""

    expected_version: StrictPositiveInt
    actor_type: GoalActorType
    actor_id: str | None = Field(default=None, max_length=255)
    summary: str = Field(min_length=1, max_length=SUMMARY_MAX_CHARS)
    objective: str | None = Field(default=None, min_length=1, max_length=OBJECTIVE_MAX_CHARS)
    deadline_at: datetime | None = None
    clear_deadline: StrictBool = False
    metadata: JsonObject = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, max_length=255)

    @field_validator("actor_id")
    @classmethod
    def _validate_actor_id(cls, value: str | None) -> str | None:
        return _validate_optional_canonical_string(value, "actor_id", max_chars=255)

    @field_validator("metadata")
    @classmethod
    def _protect_server_context(cls, value: dict[str, Any]) -> dict[str, Any]:
        if GOAL_BUDGET_CONTEXT_METADATA_KEY in value:
            raise ValueError("metadata cannot replace the server-issued goal budget context")
        if GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY in value:
            raise ValueError("metadata cannot replace the server-issued goal knowledge-base scope")
        return value

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, value: str) -> str:
        return _validate_canonical_string(value, "summary", max_chars=SUMMARY_MAX_CHARS)

    @field_validator("objective")
    @classmethod
    def _validate_objective(cls, value: str | None) -> str | None:
        return _validate_optional_canonical_string(value, "objective", max_chars=OBJECTIVE_MAX_CHARS)

    @field_validator("deadline_at")
    @classmethod
    def _validate_deadline_at(cls, value: datetime | None) -> datetime | None:
        return _validate_future_utc_naive(value, "deadline_at")

    @field_validator("idempotency_key")
    @classmethod
    def _validate_idempotency_key(cls, value: str | None) -> str | None:
        return _validate_optional_canonical_string(value, "idempotency_key", max_chars=255)

    @model_validator(mode="after")
    def _validate_meaningful_update(self) -> GoalDetailsUpdate:
        if self.deadline_at is not None and self.clear_deadline:
            raise ValueError("deadline_at and clear_deadline cannot both be set")
        if self.objective is None and self.deadline_at is None and not self.clear_deadline and not self.metadata:
            raise ValueError("goal details update must include objective, deadline_at, clear_deadline, or metadata")
        return self


class GoalCheckpoint(_StrictGoalModel):
    """Agent/system checkpoint for progress, criteria, and lifecycle updates."""

    expected_version: StrictPositiveInt
    outcome: GoalCheckpointOutcome
    actor_type: GoalActorType
    actor_id: str | None = Field(default=None, max_length=255)
    status_message: str | None = Field(default=None, max_length=SUMMARY_MAX_CHARS)
    summary: str | None = Field(default=None, max_length=SUMMARY_MAX_CHARS)
    expected_fire_at: datetime | None = None
    criterion_updates: list[GoalCriterionUpdate] = Field(default_factory=list, max_length=50)
    evidence: list[GoalEvidence] = Field(default_factory=list, max_length=20)
    source_event_id: str | None = Field(default=None, max_length=255)
    idempotency_key: str | None = Field(default=None, max_length=255)
    attention_marker_kind: GoalAttentionMarkerKind | None = None
    metadata: JsonObject = Field(default_factory=dict)

    @field_validator("actor_id")
    @classmethod
    def _validate_actor_id(cls, value: str | None) -> str | None:
        return _validate_optional_canonical_string(value, "actor_id", max_chars=255)

    @field_validator("metadata")
    @classmethod
    def _protect_server_context(cls, value: dict[str, Any]) -> dict[str, Any]:
        if GOAL_BUDGET_CONTEXT_METADATA_KEY in value:
            raise ValueError("metadata cannot replace the server-issued goal budget context")
        if GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY in value:
            raise ValueError("metadata cannot replace the server-issued goal knowledge-base scope")
        return value

    @field_validator("source_event_id")
    @classmethod
    def _validate_source_event_id(cls, value: str | None) -> str | None:
        return _validate_optional_canonical_string(value, "source_event_id", max_chars=255)

    @field_validator("idempotency_key")
    @classmethod
    def _validate_idempotency_key(cls, value: str | None) -> str | None:
        return _validate_optional_canonical_string(value, "idempotency_key", max_chars=255)

    @field_validator("status_message")
    @classmethod
    def _validate_status_message(cls, value: str | None) -> str | None:
        return _validate_optional_canonical_string(value, "status_message", max_chars=SUMMARY_MAX_CHARS)

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, value: str | None) -> str | None:
        return _validate_optional_canonical_string(value, "summary", max_chars=SUMMARY_MAX_CHARS)

    @model_validator(mode="after")
    def _require_actionable_checkpoint(self) -> GoalCheckpoint:
        if self.attention_marker_kind is not None and self.outcome != "ask_user":
            raise ValueError("attention_marker_kind can only be set when outcome is 'ask_user'")
        if self.outcome in GOAL_CHECKPOINT_OUTCOMES_REQUIRING_STATUS_MESSAGE and self.status_message is None:
            raise ValueError(f"status_message is required when outcome is {self.outcome!r}")
        if (
            self.outcome == "complete"
            and not self.evidence
            and not any(update.evidence for update in self.criterion_updates)
        ):
            raise ValueError("completed checkpoints require completion-grade evidence")
        if self.status_message is None and self.summary is None and not self.criterion_updates and not self.evidence:
            raise ValueError("checkpoint must include summary, criterion_updates, evidence, or status_message")
        return self


class GoalContinuationRequest(_StrictGoalModel):
    """Durable wake request for a goal wait."""

    actor_type: GoalActorType = "workflow"
    actor_id: str | None = Field(default=None, max_length=255)
    summary: str | None = Field(default=None, max_length=SUMMARY_MAX_CHARS)
    source_event_id: str | None = Field(default=None, max_length=255)
    idempotency_key: str = Field(max_length=255)
    metadata: JsonObject = Field(default_factory=dict)

    @field_validator("actor_id")
    @classmethod
    def _validate_actor_id(cls, value: str | None) -> str | None:
        return _validate_optional_canonical_string(value, "actor_id", max_chars=255)

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, value: str | None) -> str | None:
        return _validate_optional_canonical_string(value, "summary", max_chars=SUMMARY_MAX_CHARS)

    @field_validator("source_event_id")
    @classmethod
    def _validate_source_event_id(cls, value: str | None) -> str | None:
        return _validate_optional_canonical_string(value, "source_event_id", max_chars=255)

    @field_validator("idempotency_key")
    @classmethod
    def _validate_idempotency_key(cls, value: str) -> str:
        return _validate_canonical_string(value, "idempotency_key", max_chars=255)


class GoalContinuationCreate(_StrictGoalModel):
    """Input contract for a durable goal wait."""

    goal_id: str = Field(max_length=255)
    summary: str = Field(min_length=1, max_length=SUMMARY_MAX_CHARS)
    actor_type: GoalActorType
    actor_id: str | None = Field(max_length=255)
    workflow_id: str | None = Field(default=None, max_length=255)
    workflow_run_id: str | None = Field(default=None, max_length=255)
    wait_kind: GoalContinuationWaitKind | None = None
    expected_fire_at: datetime | None = None
    health_check_at: datetime | None = None
    expected_event: JsonObject = Field(default_factory=dict)
    idempotency_key: str = Field(min_length=1, max_length=255)
    metadata: JsonObject = Field(default_factory=dict)

    @field_validator("goal_id")
    @classmethod
    def _validate_goal_id(cls, value: str) -> str:
        return _validate_canonical_string(value, "goal_id", max_chars=255)

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, value: str) -> str:
        return _validate_canonical_string(value, "continuation.summary", max_chars=SUMMARY_MAX_CHARS)

    @field_validator("actor_id", "workflow_id", "workflow_run_id")
    @classmethod
    def _validate_optional_ids(cls, value: str | None, info) -> str | None:
        return _validate_optional_canonical_string(value, info.field_name, max_chars=255)

    @field_validator("idempotency_key")
    @classmethod
    def _validate_idempotency_key(cls, value: str) -> str:
        return _validate_canonical_string(value, "idempotency_key", max_chars=255)

    @model_validator(mode="after")
    def _require_attributable_actor(self) -> GoalContinuationCreate:
        _require_attributable_actor(self.actor_type, self.actor_id)
        return self


class GoalRunData(_StrictGoalModel):
    """Persisted goal run row."""

    id: str
    conversation_id: str
    objective: str
    status: GoalRunStatus
    version: StrictPositiveInt
    created_by_user_id: str | None = None
    current_summary: str | None = None
    current_status_message: str | None = None
    deadline_at: datetime | None = None
    extra_metadata: JsonObject = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    cancelled_at: datetime | None = None
    archived_at: datetime | None = None


class GoalCriterionData(_StrictGoalModel):
    """Persisted goal criterion row."""

    id: str
    goal_id: str
    title: str
    status: GoalCriterionStatus
    ordinal: StrictNonNegativeInt
    note: str | None = None
    evidence: list[GoalEvidence] = Field(default_factory=list)
    extra_metadata: JsonObject = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class GoalEventData(_StrictGoalModel):
    """Append-only goal event row."""

    id: str
    goal_id: str
    conversation_id: str
    sequence: StrictPositiveInt
    event_type: GoalEventType
    actor_type: GoalActorType
    actor_id: str | None = None
    from_status: GoalRunStatus | None = None
    to_status: GoalRunStatus | None = None
    from_version: StrictPositiveInt | None = None
    to_version: StrictPositiveInt | None = None
    source_event_id: str | None = None
    idempotency_key: str | None = None
    payload: JsonObject = Field(default_factory=dict)
    evidence: list[GoalEvidence] = Field(default_factory=list)
    created_at: datetime


class GoalContinuationData(_StrictGoalModel):
    """Persisted goal wait row."""

    id: str
    goal_id: str
    conversation_id: str
    goal_version: StrictPositiveInt
    status: GoalContinuationStatus
    summary: str
    workflow_id: str | None = None
    workflow_run_id: str | None = None
    wait_kind: GoalContinuationWaitKind | None = None
    expected_fire_at: datetime | None = None
    health_check_at: datetime | None = None
    expected_event: JsonObject = Field(default_factory=dict)
    idempotency_key: str | None = None
    extra_metadata: JsonObject = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    cancelled_at: datetime | None = None
    failed_at: datetime | None = None


class GoalSnapshot(_StrictGoalModel):
    """UI/runtime snapshot of a goal and its child state."""

    goal: GoalRunData
    criteria: list[GoalCriterionData] = Field(default_factory=list)

    @property
    def is_open(self) -> bool:
        return self.goal.status in GOAL_OPEN_STATUSES and self.goal.archived_at is None

    @property
    def is_agent_active(self) -> bool:
        return self.goal.status in GOAL_ACTIVE_STATUSES and self.goal.archived_at is None


def validate_goal_transition(from_status: GoalRunStatus, to_status: GoalRunStatus) -> None:
    """Validate a lifecycle transition without applying it."""
    if from_status not in GOAL_STATUSES:
        raise GoalContractError(f"Unsupported goal status: {from_status}")
    if to_status not in GOAL_STATUSES:
        raise GoalContractError(f"Unsupported goal status: {to_status}")
    if from_status in GOAL_TERMINAL_STATUSES:
        raise GoalContractError("Terminal goals cannot be checkpointed")
    if from_status == "paused" and to_status != "cancelled":
        raise GoalContractError("Paused goals must be resumed before checkpointing")


def validate_completed_checkpoint(criteria: Iterable[GoalCriterionData], checkpoint: GoalCheckpoint) -> None:
    """Reject completion that lacks evidence or contradicts open criteria."""
    if goal_status_for_checkpoint(checkpoint) != "completed":
        return
    future_statuses = {criterion.id: criterion.status for criterion in criteria}
    if not future_statuses:
        raise GoalContractError(
            "This goal has no success criteria. Define what done means with update_goal_criteria "
            "(or confirm criteria with the user), then complete with evidence per criterion."
        )
    if not checkpoint.evidence and not any(update.evidence for update in checkpoint.criterion_updates):
        raise GoalContractError("completed checkpoints require completion-grade evidence")

    for update in checkpoint.criterion_updates:
        if update.status is not None:
            future_statuses[update.criterion_id] = update.status

    incomplete = [
        criterion_id
        for criterion_id, status in future_statuses.items()
        if status not in GOAL_CRITERION_TERMINAL_SUCCESS_STATUSES
    ]
    if incomplete:
        raise GoalContractError(
            "completed goals require all criteria to be satisfied or skipped; "
            f"incomplete criteria: {', '.join(sorted(incomplete))}"
        )


def merge_json_objects(*values: Mapping[str, Any] | None) -> dict[str, Any]:
    """Merge JSON objects after validating each input is exactly an object."""
    merged: dict[str, Any] = {}
    for index, value in enumerate(values):
        if value is None:
            continue
        merged.update(_json_object(value, f"metadata[{index}]"))
    return merged
