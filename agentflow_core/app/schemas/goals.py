"""API response shapes for conversational goals."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agentflow_core.database.base import (
    ConversationMarkerData,
    ConversationMarkerKind,
)
from agentflow_core.database.goal_vocabulary import (
    GoalActorType,
    GoalCheckpointOutcome,
    GoalContinuationStatus,
    GoalContinuationWaitKind,
    GoalCriterionStatus,
    GoalEventType,
    GoalEvidenceSourceType,
    GoalRunStatus,
)
from agentflow_core.goals.metadata import GOAL_JOURNAL_METADATA_KEY
from agentflow_core.goals.models import (
    CRITERION_TITLE_MAX_CHARS,
    GOAL_ACTIVE_STATUSES,
    GOAL_CHECKPOINT_OUTCOMES,
    OBJECTIVE_MAX_CHARS,
    SUMMARY_MAX_CHARS,
    GoalContinuationData,
    GoalContinuationRequest,
    GoalCreate,
    GoalCriterionDraft,
    GoalDetailsUpdate,
    GoalEventData,
    GoalEvidence,
    GoalSnapshot,
    StrictBool,
    StrictPositiveInt,
)
from agentflow_core.goals.outbound_actions import GoalAutonomy, goal_autonomy
from agentflow_core.utils.datetime_utils import as_utc_aware, iso_or_none, seconds_between
from agentflow_core.utils.validation import is_unpadded_str

_MISSING = object()
_VALIDATION_CONVERSATION_ID = "conversation_validation"


class GoalStartCriterionRequest(BaseModel):
    """Acceptance criterion supplied when starting a goal."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=CRITERION_TITLE_MAX_CHARS)

    @model_validator(mode="after")
    def _validate_goal_criterion_contract(self) -> GoalStartCriterionRequest:
        GoalCriterionDraft(title=self.title)
        return self

    def to_goal_criterion_draft(self) -> GoalCriterionDraft:
        return GoalCriterionDraft(title=self.title)


class GoalStartRequest(BaseModel):
    """Request body for starting the active goal on a conversation."""

    model_config = ConfigDict(extra="forbid")

    objective: str = Field(min_length=1, max_length=OBJECTIVE_MAX_CHARS)
    deadline_at: datetime | None = None
    autonomy: GoalAutonomy = "supervised"
    operating_boundaries: str | None = Field(default=None, min_length=1, max_length=SUMMARY_MAX_CHARS)
    criteria: list[GoalStartCriterionRequest] = Field(default_factory=list, max_length=50)

    @field_validator("operating_boundaries")
    @classmethod
    def _validate_operating_boundaries(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_unpadded_str(value):
            raise ValueError("operating_boundaries cannot include leading or trailing whitespace")
        return value

    @model_validator(mode="after")
    def _validate_goal_create_contract(self) -> GoalStartRequest:
        GoalCreate(
            conversation_id=_VALIDATION_CONVERSATION_ID,
            objective=self.objective,
            actor_type="system",
            actor_id=None,
            deadline_at=self.deadline_at,
            criteria=[criterion.to_goal_criterion_draft() for criterion in self.criteria],
        )
        return self

    def to_goal_create(
        self,
        *,
        conversation_id: str,
        created_by_user_id: str,
        metadata: dict[str, object] | None = None,
    ) -> GoalCreate:
        goal_metadata: dict[str, object] = {} if metadata is None else dict(metadata)
        goal_metadata["autonomy"] = self.autonomy
        if self.operating_boundaries is not None:
            goal_metadata["operating_boundaries"] = self.operating_boundaries
        return GoalCreate(
            conversation_id=conversation_id,
            objective=self.objective,
            created_by_user_id=created_by_user_id,
            actor_type="user",
            actor_id=created_by_user_id,
            deadline_at=self.deadline_at,
            criteria=[criterion.to_goal_criterion_draft() for criterion in self.criteria],
            metadata=goal_metadata,
        )


class GoalActionRequest(BaseModel):
    """Optional body for user-owned goal lifecycle actions."""

    model_config = ConfigDict(extra="forbid")

    status_message: str | None = Field(default=None, min_length=1, max_length=SUMMARY_MAX_CHARS)

    @field_validator("status_message")
    @classmethod
    def _validate_status_message(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_unpadded_str(value):
            raise ValueError("status_message cannot include leading or trailing whitespace")
        return value


class GoalUpdateRequest(BaseModel):
    """Request body for editing a goal's definition."""

    model_config = ConfigDict(extra="forbid")

    expected_version: StrictPositiveInt
    summary: str = Field(min_length=1, max_length=SUMMARY_MAX_CHARS)
    objective: str | None = Field(default=None, min_length=1, max_length=OBJECTIVE_MAX_CHARS)
    deadline_at: datetime | None = None
    clear_deadline: StrictBool = False
    autonomy: GoalAutonomy | None = None
    operating_boundaries: str | None = Field(default=None, min_length=1, max_length=SUMMARY_MAX_CHARS)

    @field_validator("summary", "objective", "operating_boundaries")
    @classmethod
    def _validate_exact_strings(cls, value: str | None, info) -> str | None:
        if value is None:
            return None
        if not is_unpadded_str(value):
            raise ValueError(f"{info.field_name} cannot include leading or trailing whitespace")
        return value

    @model_validator(mode="after")
    def _validate_goal_details_update_contract(self) -> GoalUpdateRequest:
        if self.deadline_at is not None and self.clear_deadline:
            raise ValueError("deadline_at and clear_deadline cannot both be set")
        GoalDetailsUpdate(
            expected_version=self.expected_version,
            actor_type="user",
            summary=self.summary,
            objective=self.objective,
            deadline_at=self.deadline_at,
            clear_deadline=self.clear_deadline,
            metadata=self._metadata(),
        )
        return self

    def to_goal_details_update(self, *, actor_id: str) -> GoalDetailsUpdate:
        return GoalDetailsUpdate(
            expected_version=self.expected_version,
            actor_type="user",
            actor_id=actor_id,
            summary=self.summary,
            objective=self.objective,
            deadline_at=self.deadline_at,
            clear_deadline=self.clear_deadline,
            metadata=self._metadata(),
        )

    def _metadata(self) -> dict[str, object]:
        metadata: dict[str, object] = {}
        if self.autonomy is not None:
            metadata["autonomy"] = self.autonomy
        if self.operating_boundaries is not None:
            metadata["operating_boundaries"] = self.operating_boundaries
        return metadata


class GoalContinuationCallbackRequest(BaseModel):
    """Internal request body for a workflow terminal callback."""

    model_config = ConfigDict(extra="forbid")

    actor_id: str | None = Field(default=None, min_length=1, max_length=255)
    summary: str | None = Field(default=None, min_length=1, max_length=SUMMARY_MAX_CHARS)
    source_event_id: str | None = Field(default=None, min_length=1, max_length=255)
    idempotency_key: str = Field(min_length=1, max_length=255)
    metadata: dict[str, object] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_continuation_callback_contract(self) -> GoalContinuationCallbackRequest:
        GoalContinuationRequest(
            actor_type="workflow",
            actor_id=self.actor_id,
            summary=self.summary,
            source_event_id=self.source_event_id,
            idempotency_key=self.idempotency_key,
            metadata=dict(self.metadata),
        )
        return self


class GoalOverviewEvidenceResponse(BaseModel):
    """Evidence item shown in the conversation goal panel."""

    source_type: GoalEvidenceSourceType
    source_id: str
    summary: str


class GoalOverviewGoalResponse(BaseModel):
    """Current active goal state for the conversation goal panel."""

    id: str
    conversation_id: str
    objective: str
    autonomy: GoalAutonomy
    status: GoalRunStatus
    version: int
    created_by_user_id: str | None = None
    current_summary: str | None = None
    current_status_message: str | None = None
    journal: str | None
    deadline_at: str | None = None
    created_at: str
    updated_at: str
    completed_at: str | None = None
    cancelled_at: str | None = None
    archived_at: str | None = None
    elapsed_seconds: int
    seconds_until_deadline: int | None = None
    is_overdue: bool = False
    is_active: bool
    is_paused: bool
    is_archived: bool


class GoalOverviewCriterionResponse(BaseModel):
    """Acceptance criterion row for the conversation goal panel."""

    id: str
    title: str
    status: GoalCriterionStatus
    ordinal: int
    note: str | None = None
    evidence: list[GoalOverviewEvidenceResponse] = Field(default_factory=list)
    created_at: str
    updated_at: str


class GoalOverviewAttentionResponse(BaseModel):
    """Active goal-owned marker shown in the conversation goal panel."""

    id: str
    kind: ConversationMarkerKind
    created_at: str
    updated_at: str


class GoalOverviewContinuationResponse(BaseModel):
    """External wait row shown in the conversation goal panel."""

    id: str
    goal_id: str
    status: GoalContinuationStatus
    summary: str
    workflow_id: str | None
    workflow_run_id: str | None
    wait_kind: GoalContinuationWaitKind | None = None
    expected_fire_at: str | None
    health_check_at: str | None = None
    created_at: str
    updated_at: str
    completed_at: str | None = None
    cancelled_at: str | None = None
    failed_at: str | None = None


class GoalOverviewEventResponse(BaseModel):
    """Compact goal event row for the conversation goal panel timeline."""

    id: str
    sequence: int
    event_type: GoalEventType
    actor_type: GoalActorType
    actor_id: str | None = None
    from_status: GoalRunStatus | None = None
    to_status: GoalRunStatus | None = None
    from_version: int | None = None
    to_version: int | None = None
    source_event_id: str | None = None
    outcome: GoalCheckpointOutcome | None = None
    summary: str | None = None
    status_message: str | None = None
    expected_fire_at: str | None
    is_current_status: bool = False
    resolved_by_event_id: str | None = None
    resolved_at: str | None = None
    evidence: list[GoalOverviewEvidenceResponse] = Field(default_factory=list)
    continuation_status: GoalContinuationStatus | None = None
    continuation_reason: str | None = None
    created_at: str


class GoalOverviewResponse(BaseModel):
    """Conversation-scoped goal overview for the right-side goal panel."""

    conversation_id: str
    timeline_total: int = Field(ge=0)
    goal: GoalOverviewGoalResponse | None = None
    criteria: list[GoalOverviewCriterionResponse] = Field(default_factory=list)
    attention: GoalOverviewAttentionResponse | None = None
    continuations: list[GoalOverviewContinuationResponse] = Field(default_factory=list)
    timeline: list[GoalOverviewEventResponse] = Field(default_factory=list)


class GoalEventsResponse(BaseModel):
    """Cursor page of events for the latest visible conversation goal."""

    goal_id: str
    events: list[GoalOverviewEventResponse]
    has_more: bool


def goal_overview_response(
    *,
    conversation_id: str,
    snapshot: GoalSnapshot | None,
    timeline_total: int,
    reference_time: datetime | None,
    events: Sequence[GoalEventData] = (),
    continuations: Sequence[GoalContinuationData] = (),
    attention_marker: ConversationMarkerData | None = None,
) -> GoalOverviewResponse:
    if snapshot is None:
        return GoalOverviewResponse(conversation_id=conversation_id, timeline_total=timeline_total)
    if reference_time is None:
        raise ValueError("Goal projection requires its database reference time")
    return GoalOverviewResponse(
        conversation_id=conversation_id,
        timeline_total=timeline_total,
        goal=_goal_response(snapshot, reference_time=reference_time),
        criteria=_criterion_responses(snapshot),
        attention=_attention_response(attention_marker) if attention_marker is not None else None,
        continuations=[_continuation_response(continuation) for continuation in continuations],
        timeline=goal_event_responses(snapshot, events),
    )


def _evidence_response(evidence: GoalEvidence) -> GoalOverviewEvidenceResponse:
    return GoalOverviewEvidenceResponse(
        source_type=evidence.source_type,
        source_id=evidence.source_id,
        summary=evidence.summary,
    )


def _goal_response(snapshot: GoalSnapshot, *, reference_time: datetime) -> GoalOverviewGoalResponse:
    goal = snapshot.goal
    closed_at = goal.archived_at or goal.completed_at or goal.cancelled_at
    seconds_until_deadline = seconds_between(reference_time, goal.deadline_at) if goal.deadline_at else None
    return GoalOverviewGoalResponse(
        id=goal.id,
        conversation_id=goal.conversation_id,
        objective=goal.objective,
        autonomy=goal_autonomy(goal.extra_metadata),
        status=goal.status,
        version=goal.version,
        created_by_user_id=goal.created_by_user_id,
        current_summary=goal.current_summary,
        current_status_message=goal.current_status_message,
        journal=goal.extra_metadata.get(GOAL_JOURNAL_METADATA_KEY),
        deadline_at=iso_or_none(goal.deadline_at, assume_utc=True),
        created_at=as_utc_aware(goal.created_at).isoformat(),
        updated_at=as_utc_aware(goal.updated_at).isoformat(),
        completed_at=iso_or_none(goal.completed_at, assume_utc=True),
        cancelled_at=iso_or_none(goal.cancelled_at, assume_utc=True),
        archived_at=iso_or_none(goal.archived_at, assume_utc=True),
        elapsed_seconds=max(
            0, seconds_between(goal.created_at, closed_at if closed_at is not None else reference_time)
        ),
        seconds_until_deadline=seconds_until_deadline,
        is_overdue=closed_at is None and seconds_until_deadline is not None and seconds_until_deadline < 0,
        is_active=goal.status in GOAL_ACTIVE_STATUSES and goal.archived_at is None,
        is_paused=goal.status == "paused" and goal.archived_at is None,
        is_archived=goal.archived_at is not None,
    )


def _criterion_responses(snapshot: GoalSnapshot) -> list[GoalOverviewCriterionResponse]:
    return [
        GoalOverviewCriterionResponse(
            id=criterion.id,
            title=criterion.title,
            status=criterion.status,
            ordinal=criterion.ordinal,
            note=criterion.note,
            evidence=[_evidence_response(evidence) for evidence in criterion.evidence],
            created_at=as_utc_aware(criterion.created_at).isoformat(),
            updated_at=as_utc_aware(criterion.updated_at).isoformat(),
        )
        for criterion in snapshot.criteria
    ]


def _attention_response(marker: ConversationMarkerData) -> GoalOverviewAttentionResponse:
    return GoalOverviewAttentionResponse(
        id=marker.id,
        kind=marker.kind,
        created_at=as_utc_aware(marker.created_at).isoformat(),
        updated_at=as_utc_aware(marker.updated_at).isoformat(),
    )


def _continuation_response(continuation: GoalContinuationData) -> GoalOverviewContinuationResponse:
    return GoalOverviewContinuationResponse(
        id=continuation.id,
        goal_id=continuation.goal_id,
        status=continuation.status,
        summary=continuation.summary,
        workflow_id=continuation.workflow_id,
        workflow_run_id=continuation.workflow_run_id,
        wait_kind=continuation.wait_kind,
        expected_fire_at=iso_or_none(continuation.expected_fire_at, assume_utc=True),
        health_check_at=iso_or_none(continuation.health_check_at, assume_utc=True),
        created_at=as_utc_aware(continuation.created_at).isoformat(),
        updated_at=as_utc_aware(continuation.updated_at).isoformat(),
        completed_at=iso_or_none(continuation.completed_at, assume_utc=True),
        cancelled_at=iso_or_none(continuation.cancelled_at, assume_utc=True),
        failed_at=iso_or_none(continuation.failed_at, assume_utc=True),
    )


def goal_event_responses(
    snapshot: GoalSnapshot,
    events: Sequence[GoalEventData],
    *,
    next_status_event: GoalEventData | None = None,
) -> list[GoalOverviewEventResponse]:
    ordered_events = sorted(events, key=lambda event: event.sequence)
    next_status_events = _next_status_event_by_sequence(
        ordered_events,
        next_status_event=next_status_event,
    )
    return [
        _event_response(
            event,
            is_current_status=_is_current_status_event(snapshot, event),
            resolved_by_event=_resolved_by_event(snapshot, event, next_status_events),
        )
        for event in ordered_events
    ]


def _event_response(
    event: GoalEventData,
    *,
    is_current_status: bool = False,
    resolved_by_event: GoalEventData | None = None,
) -> GoalOverviewEventResponse:
    return GoalOverviewEventResponse(
        id=event.id,
        sequence=event.sequence,
        event_type=event.event_type,
        actor_type=event.actor_type,
        actor_id=event.actor_id,
        from_status=event.from_status,
        to_status=event.to_status,
        from_version=event.from_version,
        to_version=event.to_version,
        source_event_id=event.source_event_id,
        outcome=_payload_outcome(event.payload),
        summary=_payload_string(event.payload, "summary"),
        status_message=_payload_string(event.payload, "status_message"),
        expected_fire_at=_payload_string(event.payload, "expected_fire_at"),
        is_current_status=is_current_status,
        resolved_by_event_id=resolved_by_event.id if resolved_by_event is not None else None,
        resolved_at=iso_or_none(resolved_by_event.created_at, assume_utc=True)
        if resolved_by_event is not None
        else None,
        evidence=[_evidence_response(evidence) for evidence in event.evidence],
        continuation_status=_payload_continuation_status(event.payload)
        if event.event_type == "continuation_closed"
        else None,
        continuation_reason=_payload_string(event.payload, "reason")
        if event.event_type in {"continuation_closed", "continuation_ignored"}
        else None,
        created_at=as_utc_aware(event.created_at).isoformat(),
    )


def _is_current_status_event(snapshot: GoalSnapshot, event: GoalEventData) -> bool:
    return event.to_status == snapshot.goal.status and event.to_version == snapshot.goal.version


def _resolved_by_event(
    snapshot: GoalSnapshot,
    event: GoalEventData,
    next_status_events: Mapping[int, GoalEventData | None],
) -> GoalEventData | None:
    if not _is_checkpoint_wait_event(event) or _is_current_status_event(snapshot, event):
        return None
    if event.to_version is None:
        return None
    if snapshot.goal.version <= event.to_version and snapshot.goal.status == event.to_status:
        return None
    return next_status_events.get(event.sequence)


def _next_status_event_by_sequence(
    events: Sequence[GoalEventData],
    *,
    next_status_event: GoalEventData | None = None,
) -> dict[int, GoalEventData | None]:
    next_status_events: dict[int, GoalEventData | None] = {}
    for event in reversed(events):
        next_status_events[event.sequence] = next_status_event
        if event.to_status is not None:
            next_status_event = event
    return next_status_events


def _is_checkpoint_wait_event(event: GoalEventData) -> bool:
    if event.event_type != "checkpointed":
        return False
    outcome = _payload_outcome(event.payload)
    return outcome in {"ask_user", "wait", "block"} or event.to_status in {"waiting", "blocked"}


def _payload_string(payload: Mapping[str, object], key: str) -> str | None:
    value = payload.get(key, _MISSING)
    if value is _MISSING or value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"goal event payload.{key} must be a string")
    return value


def _payload_outcome(payload: Mapping[str, object]) -> GoalCheckpointOutcome | None:
    value = _payload_string(payload, "outcome")
    if value is None:
        return None
    if value not in GOAL_CHECKPOINT_OUTCOMES:
        raise ValueError(f"goal event payload.outcome is invalid: {value}")
    return cast(GoalCheckpointOutcome, value)


def _payload_continuation_status(payload: Mapping[str, object]) -> GoalContinuationStatus | None:
    value = _payload_string(payload, "status")
    if value is None:
        return None
    if value not in {"active", "completed", "cancelled", "failed"}:
        raise ValueError(f"goal event payload.status is invalid: {value}")
    return cast(GoalContinuationStatus, value)
