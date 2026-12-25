"""Mutation records and pure helpers GoalService shares (split from GoalService for ORG-1/module-size)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from typing import Any
import uuid

from sqlalchemy.exc import IntegrityError

from agentflow_core.database.base import ATTENTION_REMINDERS_METADATA_KEY
from agentflow_core.database.goal_vocabulary import (
    GOAL_ACTOR_TYPE_VALUES,
    GoalActorType,
    GoalContinuationStatus,
    GoalEventType,
)
from agentflow_core.goals.errors import GoalServiceError
from agentflow_core.goals.models import GoalContinuationData, GoalCriterionUpdate, GoalRunData, GoalSnapshot
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.validation import is_exact_str

logger = get_logger()

_CONTINUATION_FOLLOW_UP_STATUSES = frozenset({"in_progress", "waiting"})


def log_goal_state_change(
    message: str,
    *,
    event: str,
    goal_id: str,
    conversation_id: str,
    status: str,
    version: int,
    event_sequence: int | None = None,
    data: Mapping[str, Any] | None = None,
) -> None:
    log_data: dict[str, Any] = {
        "goal_id": goal_id,
        "conversation_id": conversation_id,
        "status": status,
        "version": version,
    }
    if event_sequence is not None:
        log_data["event_sequence"] = event_sequence
    if data:
        log_data.update(data)
    logger.info(message, event=event, data=log_data, conversation_id=conversation_id)


@dataclass(frozen=True, slots=True)
class GoalContinuationRequestRecord:
    """Persisted continuation request plus the goal snapshot it should act on."""

    snapshot: GoalSnapshot
    continuation_id: str
    idempotency_key: str
    event_type: GoalEventType | None
    actor_type: GoalActorType
    actor_id: str
    summary: str | None = None
    source_event_id: str | None = None
    metadata: dict[str, Any] | None = None
    continuation_status: GoalContinuationStatus | None = None
    duplicate: bool = False

    @property
    def should_run_follow_up(self) -> bool:
        return (
            self.event_type == "continuation_requested"
            and self.snapshot.goal.status in _CONTINUATION_FOLLOW_UP_STATUSES
            and self.continuation_status in {"active", "completed"}
        )


@dataclass(frozen=True, slots=True)
class GoalContinuationRequestMutation:
    record: GoalContinuationRequestRecord
    event_sequence: int | None = None
    closed_continuation: GoalContinuationData | None = None


@dataclass(frozen=True, slots=True)
class GoalContinuationMutation:
    continuation: GoalContinuationData
    goal: GoalRunData
    event_sequence: int | None


@dataclass(frozen=True, slots=True)
class GoalCheckpointMutation:
    snapshot: GoalSnapshot
    before: GoalRunData
    event_sequence: int | None
    closed_continuations: tuple[GoalContinuationData, ...] = ()


def continuation_request_transition_event_type(
    closed_continuation: GoalContinuationData | None,
    event_type: GoalEventType | None,
) -> GoalEventType | None:
    """Which transition a continuation-request mutation renders.

    Closing the continuation is the model-visible change when one was closed;
    otherwise the request's own event type is, and on the idempotent-replay path
    there is nothing new to render at all (``event_type`` is ``None`` there).
    """
    return "continuation_closed" if closed_continuation is not None else event_type


def validate_continuation_actor(actor_type: GoalActorType, actor_id: str | None) -> str:
    if actor_type not in GOAL_ACTOR_TYPE_VALUES:
        raise GoalServiceError(f"Unsupported goal actor type: {actor_type!r}")
    if not is_exact_str(actor_id):
        raise GoalServiceError("Goal continuation actor_id must be a non-empty exact string")
    return actor_id


def reject_attention_reminder_metadata(metadata: Mapping[str, Any]) -> None:
    if ATTENTION_REMINDERS_METADATA_KEY in metadata:
        raise GoalServiceError(f"{ATTENTION_REMINDERS_METADATA_KEY} is reserved for system reminders")


def criterion_update_payload(updates: Sequence[GoalCriterionUpdate]) -> list[dict[str, Any]]:
    return [item.model_dump(mode="json", exclude_none=True) for item in updates]


def new_goal_record_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def canonical_json_dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def looks_like_open_goal_conflict(exc: IntegrityError) -> bool:
    message = str(exc).lower()
    return "uq_goal_runs_one_open_per_conversation" in message
