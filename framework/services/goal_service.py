"""Persistence service for conversational goals."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import json
from typing import TYPE_CHECKING, Any
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from framework.database.base import ConversationMarkerKind
from framework.database.connection import get_database
from framework.goals.conversation_markers import (
    ATTENTION_REMINDER_ACTOR_ID,
    ATTENTION_REMINDERS_METADATA_KEY,
    GOAL_MARKER_SOURCE_TYPE,
    goal_attention_marker_id,
    goal_attention_marker_kind,
    goal_attention_marker_value,
    goal_user_attention_marker_kind,
)
from framework.goals.metadata import (
    GOAL_JOURNAL_METADATA_KEY,
    GOAL_METADATA_ACTIVE_EVENT_SEQUENCE_KEY,
    GOAL_METADATA_ACTIVE_ID_KEY,
    GOAL_METADATA_ACTIVE_STATUS_KEY,
    GOAL_METADATA_ACTIVE_VERSION_KEY,
    GOAL_METADATA_LAST_EVENT_SEQUENCE_KEY,
    GOAL_METADATA_LAST_ID_KEY,
    GOAL_METADATA_LAST_STATUS_KEY,
    GOAL_METADATA_LAST_VERSION_KEY,
)
from framework.goals.models import (
    GOAL_ACTIVE_CONTINUATION_STATUS_VALUES,
    GOAL_ACTIVE_STATUS_VALUES,
    GOAL_ACTIVE_STATUSES,
    GOAL_ACTOR_TYPE_VALUES,
    GOAL_JOURNAL_MAX_CHARS,
    GOAL_OPEN_STATUS_VALUES,
    GOAL_OPEN_STATUSES,
    GOAL_TERMINAL_STATUSES,
    GoalActorType,
    GoalCheckpoint,
    GoalContinuationCreate,
    GoalContinuationData,
    GoalContinuationRequest,
    GoalContinuationStatus,
    GoalCreate,
    GoalCriterionData,
    GoalCriterionDraft,
    GoalCriterionUpdate,
    GoalDetailsUpdate,
    GoalEventData,
    GoalEventType,
    GoalEvidence,
    GoalRunData,
    GoalRunStatus,
    GoalSnapshot,
    GoalTurnReviewFinding,
    goal_status_for_checkpoint,
    merge_json_objects,
    validate_completed_checkpoint,
    validate_goal_transition,
)
from framework.goals.outbound_actions import reject_reserved_goal_autonomy_metadata
from framework.goals.transition_events import GoalTransitionState, render_goal_transition
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_service import ConversationService
from framework.services.goal_progress_jobs import enqueue_goal_progress_follow_up
from framework.services.system_events import OpenConversationGoalSystemEventAction, SystemEventKind, write_system_event
from framework.streaming.conversation_stream_notifications import notify_conversation_stream_changed
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()

if TYPE_CHECKING:
    from framework.services.goal_wake import WakeReason

_ACTIVE_STATUS_SQL = "(" + ", ".join(f"'{status}'" for status in GOAL_ACTIVE_STATUS_VALUES) + ")"
_OPEN_STATUS_SQL = "(" + ", ".join(f"'{status}'" for status in GOAL_OPEN_STATUS_VALUES) + ")"
_ACTIVE_GOAL_WHERE_SQL = f"status IN {_ACTIVE_STATUS_SQL} AND archived_at IS NULL"
_OPEN_GOAL_WHERE_SQL = f"status IN {_OPEN_STATUS_SQL} AND archived_at IS NULL"
_GOAL_ID_PREFIX = "goal"
_CRITERION_ID_PREFIX = "gcrit"
_CONTINUATION_ID_PREFIX = "gcont"
_EVENT_ID_PREFIX = "gevt"
_CONTINUATION_FOLLOW_UP_STATUSES = frozenset({"in_progress", "waiting"})
_ACTIVE_CONTINUATION_STATUS_SQL = (
    "(" + ", ".join(f"'{status}'" for status in GOAL_ACTIVE_CONTINUATION_STATUS_VALUES) + ")"
)
GOAL_REMINDER_LAST_MESSAGE_COUNT_KEY = "goal_reminder_last_message_count"
_GOAL_STATE_DIGEST_METADATA_KEY = "goal_state_digest"
_USER_GOAL_ACTION_ACTOR_TYPE = "user"


def _goal_completed_part_id(goal_id: str) -> str:
    return f"goal_completed_{goal_id}"


def _goal_transition_part_id_prefix(goal_id: str) -> str:
    return f"goal_transition_{goal_id}_"


def _goal_transition_part_id(goal_id: str, event_sequence: int) -> str:
    """Derive one durable part id per appended goal event.

    ``goal_events.sequence`` is unique and monotonic per goal, so a replayed
    transition rewrites its own row with identical bytes instead of appending a
    duplicate. That is what keeps a rebuilt history byte-stable.
    """
    return f"{_goal_transition_part_id_prefix(goal_id)}{event_sequence}"


def _goal_state_reanchor_part_id(goal_id: str, visible_message_count: int) -> str:
    """Derive one durable part id per periodic re-anchor.

    Shares the transition prefix so a re-anchor counts as the goal's newest
    transition event for digest purposes, and is keyed by the visible message
    count that made it due, which is monotonic and already computed -- so a
    retried turn rewrites the same row instead of appending a second copy.
    """
    return f"{_goal_transition_part_id_prefix(goal_id)}reanchor_{visible_message_count}"


def _goal_duration_seconds(started_at: datetime, ended_at: datetime) -> int:
    return max(0, int((ended_at - started_at).total_seconds()))


def _pluralize_count(value: int, unit: str) -> str:
    suffix = "" if value == 1 else "s"
    return f"{value} {unit}{suffix}"


def _goal_duration_label(duration_seconds: int) -> str:
    if duration_seconds < 60:
        return "under 1 minute"
    minutes = duration_seconds // 60
    if minutes < 60:
        return _pluralize_count(minutes, "minute")
    hours = minutes // 60
    remaining_minutes = minutes % 60
    if hours < 24:
        if remaining_minutes:
            return f"{_pluralize_count(hours, 'hour')} {_pluralize_count(remaining_minutes, 'minute')}"
        return _pluralize_count(hours, "hour")
    days = hours // 24
    remaining_hours = hours % 24
    if remaining_hours:
        return f"{_pluralize_count(days, 'day')} {_pluralize_count(remaining_hours, 'hour')}"
    return _pluralize_count(days, "day")


def _drift_finding_lines(findings: Sequence[GoalTurnReviewFinding]) -> list[str]:
    return [f"- {finding.inconsistency} → {finding.recommendation}" for finding in findings]


def _log_goal_state_change(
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


class GoalServiceError(ValueError):
    """Base class for goal service errors."""


class GoalContinuationFollowUpEnqueueError(RuntimeError):
    """Raised when a continuation callback cannot queue its follow-up job."""


class GoalNotFoundError(LookupError):
    """Raised when a goal id does not exist."""


class ActiveGoalConflictError(GoalServiceError):
    """Raised when a conversation already has an open goal."""


class GoalVersionConflictError(GoalServiceError):
    """Raised when a checkpoint expected a stale goal version."""

    def __init__(self, goal_id: str, expected_version: int, current_version: int) -> None:
        self.goal_id = goal_id
        self.expected_version = expected_version
        self.current_version = current_version
        super().__init__(
            f"Goal {goal_id} version conflict: expected {expected_version}, current version is {current_version}"
        )


class GoalAttentionEpisodeConflictError(GoalServiceError):
    """Raised when a reminder targets an attention episode that is no longer active."""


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
class _GoalContinuationRequestMutation:
    record: GoalContinuationRequestRecord
    event_sequence: int | None = None
    closed_continuation: GoalContinuationData | None = None
    transition_event_type: GoalEventType | None = None
    after_state: GoalTransitionState | None = None


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _event_id_for_idempotency(goal_id: str, idempotency_key: str) -> str:
    return f"{_EVENT_ID_PREFIX}_{uuid.uuid5(uuid.NAMESPACE_URL, f'{goal_id}:{idempotency_key}').hex[:16]}"


def _continuation_request_transition_event_type(
    closed_continuation: GoalContinuationData | None,
    event_type: GoalEventType | None,
) -> GoalEventType | None:
    """Which transition a continuation-request mutation renders.

    Closing the continuation is the model-visible change when one was closed;
    otherwise the request's own event type is, and on the idempotent-replay path
    there is nothing new to render at all (``event_type`` is ``None`` there).
    """
    return "continuation_closed" if closed_continuation is not None else event_type


def _validate_continuation_actor(actor_type: GoalActorType, actor_id: str | None) -> str:
    if actor_type not in GOAL_ACTOR_TYPE_VALUES:
        raise GoalServiceError(f"Unsupported goal actor type: {actor_type!r}")
    if not isinstance(actor_id, str) or not actor_id or actor_id != actor_id.strip():
        raise GoalServiceError("Goal continuation actor_id must be a non-empty exact string")
    return actor_id


def _json_dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _reject_attention_reminder_metadata(metadata: Mapping[str, Any]) -> None:
    if ATTENTION_REMINDERS_METADATA_KEY in metadata:
        raise GoalServiceError(f"{ATTENTION_REMINDERS_METADATA_KEY} is reserved for system reminders")


def _json_object_from_db(value: Any, field_name: str) -> dict[str, Any]:
    if value is None:
        raise ValueError(f"{field_name} cannot be null")
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be a JSON object")
    return dict(value)


def _json_list_from_db(value: Any, field_name: str) -> list[Any]:
    if value is None:
        raise ValueError(f"{field_name} cannot be null")
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a JSON array")
    return list(value)


def _evidence_payload(evidence: Sequence[GoalEvidence]) -> list[dict[str, Any]]:
    return [item.model_dump(mode="json") for item in evidence]


def _criterion_update_payload(updates: Sequence[GoalCriterionUpdate]) -> list[dict[str, Any]]:
    return [item.model_dump(mode="json", exclude_none=True) for item in updates]


class GoalService:
    """Create, read, and checkpoint durable conversation goals."""

    @staticmethod
    async def create_goal(payload: GoalCreate) -> GoalSnapshot:
        _reject_attention_reminder_metadata(payload.metadata)
        now = utc_now_naive()
        goal_id = _new_id(_GOAL_ID_PREFIX)
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                existing = await session.execute(
                    sa.text(
                        f"""
                        SELECT id
                        FROM goal_runs
                        WHERE conversation_id = :conversation_id
                          AND {_OPEN_GOAL_WHERE_SQL}
                        LIMIT 1
                        """
                    ),
                    {"conversation_id": payload.conversation_id},
                )
                existing_goal_id = existing.scalar_one_or_none()
                if existing_goal_id is not None:
                    raise ActiveGoalConflictError(
                        f"Conversation {payload.conversation_id} already has active goal {existing_goal_id}"
                    )

                await session.execute(
                    sa.text(
                        """
                        INSERT INTO goal_runs (
                            id,
                            conversation_id,
                            created_by_user_id,
                            objective,
                            status,
                            version,
                            current_status_message,
                            deadline_at,
                            extra_metadata,
                            created_at,
                            updated_at
                        )
                        VALUES (
                            :id,
                            :conversation_id,
                            :created_by_user_id,
                            :objective,
                            'in_progress',
                            1,
                            NULL,
                            :deadline_at,
                            CAST(:extra_metadata AS jsonb),
                            :created_at,
                            :updated_at
                        )
                        """
                    ),
                    {
                        "id": goal_id,
                        "conversation_id": payload.conversation_id,
                        "created_by_user_id": payload.created_by_user_id,
                        "objective": payload.objective,
                        "deadline_at": payload.deadline_at,
                        "extra_metadata": _json_dumps(payload.metadata),
                        "created_at": now,
                        "updated_at": now,
                    },
                )

                await GoalService._insert_criteria(
                    session,
                    goal_id=goal_id,
                    criteria=payload.criteria,
                    start_ordinal=0,
                    now=now,
                )

                event_sequence = await GoalService._append_event(
                    session,
                    event_type="created",
                    goal_id=goal_id,
                    conversation_id=payload.conversation_id,
                    actor_type=payload.actor_type,
                    actor_id=payload.actor_id,
                    from_status=None,
                    to_status="in_progress",
                    from_version=None,
                    to_version=1,
                    source_event_id=None,
                    idempotency_key=None,
                    payload={"criteria_count": len(payload.criteria)},
                    evidence=[],
                    now=now,
                )
                await GoalService._refresh_conversation_goal_summary(
                    session,
                    conversation_id=payload.conversation_id,
                    goal_id=goal_id,
                    status="in_progress",
                    version=1,
                    event_sequence=event_sequence,
                    now=now,
                )
                snapshot = await GoalService._fetch_snapshot(session, goal_id)
                after_state = await GoalService._capture_transition_state(session, goal_id, snapshot=snapshot)
                await session.commit()
                _log_goal_state_change(
                    "Created conversation goal",
                    event="goal_created",
                    goal_id=goal_id,
                    conversation_id=payload.conversation_id,
                    status=snapshot.goal.status,
                    version=snapshot.goal.version,
                    event_sequence=event_sequence,
                    data={"criteria_count": len(snapshot.criteria)},
                )
                await GoalService._write_goal_transition_event(
                    event_type="created",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                await notify_conversation_stream_changed(payload.conversation_id)
                return snapshot
        except IntegrityError as exc:
            if _looks_like_open_goal_conflict(exc):
                raise ActiveGoalConflictError(
                    f"Conversation {payload.conversation_id} already has an open goal"
                ) from exc
            logger.error(f"Failed to create goal for conversation {payload.conversation_id}: {exc}", exc_info=True)
            raise
        except (ActiveGoalConflictError, GoalServiceError, GoalNotFoundError):
            raise
        except SQLAlchemyError as exc:
            logger.error(f"Failed to create goal for conversation {payload.conversation_id}: {exc}", exc_info=True)
            raise

    @staticmethod
    async def get_goal(goal_id: str) -> GoalSnapshot | None:
        db = await get_database()
        async with db.async_session_factory() as session:
            return await GoalService._fetch_optional_snapshot(session, goal_id)

    @staticmethod
    async def get_active_goal(conversation_id: str) -> GoalSnapshot | None:
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    f"""
                    SELECT id
                    FROM goal_runs
                    WHERE conversation_id = :conversation_id
                      AND {_ACTIVE_GOAL_WHERE_SQL}
                    ORDER BY updated_at DESC, created_at DESC
                    LIMIT 1
                    """
                ),
                {"conversation_id": conversation_id},
            )
            goal_id = result.scalar_one_or_none()
            if goal_id is None:
                return None
            return await GoalService._fetch_snapshot(session, str(goal_id))

    @staticmethod
    async def get_latest_conversation_goal(conversation_id: str) -> GoalSnapshot | None:
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    """
                    SELECT id
                    FROM goal_runs
                    WHERE conversation_id = :conversation_id
                      AND archived_at IS NULL
                    ORDER BY updated_at DESC, created_at DESC
                    LIMIT 1
                    """
                ),
                {"conversation_id": conversation_id},
            )
            goal_id = result.scalar_one_or_none()
            if goal_id is None:
                return None
            return await GoalService._fetch_snapshot(session, str(goal_id))

    @staticmethod
    async def pause_conversation_goal(
        conversation_id: str,
        *,
        user_id: str,
        status_message: str | None = None,
    ) -> GoalSnapshot:
        """Pause the current non-archived goal so it stops steering future turns."""
        return await GoalService._transition_current_open_goal(
            conversation_id,
            user_id=user_id,
            event_type="paused",
            to_status="paused",
            allowed_statuses=GOAL_ACTIVE_STATUSES,
            status_message=status_message or "Paused by user.",
            close_active_continuations=True,
        )

    @staticmethod
    async def cancel_conversation_goal(
        conversation_id: str,
        *,
        user_id: str,
        status_message: str | None = None,
    ) -> GoalSnapshot:
        """Cancel the current open goal through the checkpoint state machine."""
        snapshot = await GoalService.get_latest_conversation_goal(conversation_id)
        if snapshot is None or not snapshot.is_open:
            raise GoalNotFoundError(f"Conversation {conversation_id} has no open goal")
        return await GoalService.record_checkpoint(
            snapshot.goal.id,
            GoalCheckpoint(
                expected_version=snapshot.goal.version,
                outcome="cancel",
                actor_type="user",
                actor_id=user_id,
                status_message="Cancelled by user." if status_message is None else status_message,
            ),
        )

    @staticmethod
    async def resume_conversation_goal(
        conversation_id: str,
        *,
        user_id: str,
        status_message: str | None = None,
    ) -> GoalSnapshot:
        """Resume a paused goal and make it active goal context again."""
        snapshot = await GoalService._transition_current_open_goal(
            conversation_id,
            user_id=user_id,
            event_type="resumed",
            to_status="in_progress",
            allowed_statuses=frozenset({"paused"}),
            status_message=status_message or "Resumed by user.",
            close_active_continuations=False,
        )
        await enqueue_goal_progress_follow_up(
            snapshot=snapshot,
            reason_key="resumed",
            run_user_id=user_id,
        )
        return snapshot

    @staticmethod
    async def archive_conversation_goal(
        conversation_id: str,
        *,
        user_id: str,
        status_message: str | None = None,
    ) -> GoalSnapshot:
        """Archive the latest visible goal without rewriting its lifecycle result."""
        now = utc_now_naive()
        closed_continuations: list[GoalContinuationData] = []
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                goal = await GoalService._fetch_latest_unarchived_goal_for_update(session, conversation_id)
                next_version = goal.version + 1
                archived_goal = await GoalService._archive_goal_run(
                    session,
                    goal=goal,
                    version=next_version,
                    status_message=status_message or "Archived by user.",
                    now=now,
                )
                closed_continuations = (
                    await GoalService._close_open_continuations(session, goal_id=goal.id, status="cancelled", now=now)
                    or []
                )
                event_sequence = await GoalService._append_event(
                    session,
                    event_type="archived",
                    goal_id=goal.id,
                    conversation_id=goal.conversation_id,
                    actor_type=_USER_GOAL_ACTION_ACTOR_TYPE,
                    actor_id=user_id,
                    from_status=goal.status,
                    to_status=goal.status,
                    from_version=goal.version,
                    to_version=next_version,
                    source_event_id=None,
                    idempotency_key=None,
                    payload={"status_message": archived_goal.current_status_message},
                    evidence=[],
                    now=now,
                )
                await GoalService._refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal.id,
                    status=archived_goal.status,
                    version=archived_goal.version,
                    event_sequence=event_sequence,
                    now=now,
                    remember_as_last=False,
                )
                await GoalService._project_goal_attention_marker(session, goal=archived_goal, now=now)
                snapshot = await GoalService._fetch_snapshot(session, goal.id)
                after_state = await GoalService._capture_transition_state(session, goal.id, snapshot=snapshot)
                await session.commit()
                _log_goal_state_change(
                    "Archived conversation goal",
                    event="goal_archived",
                    goal_id=goal.id,
                    conversation_id=goal.conversation_id,
                    status=snapshot.goal.status,
                    version=snapshot.goal.version,
                    event_sequence=event_sequence,
                    data={"actor_type": _USER_GOAL_ACTION_ACTOR_TYPE, "actor_id": user_id},
                )
                await GoalService._write_goal_transition_event(
                    event_type="archived",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                await notify_conversation_stream_changed(goal.conversation_id)
                await GoalService._cancel_transports_for_closed_continuations(
                    closed_continuations,
                    reason="AgentFlow goal archived.",
                )
                return snapshot
        except (GoalNotFoundError, GoalServiceError):
            raise
        except SQLAlchemyError as exc:
            logger.error(f"Failed to archive goal for conversation {conversation_id}: {exc}", exc_info=True)
            raise

    @staticmethod
    async def reopen_conversation_goal(
        conversation_id: str,
        *,
        triggered_by_id: str,
        run_user_id: str,
        status_message: str,
        evidence: Sequence[GoalEvidence] = (),
        triggered_by_type: str = _USER_GOAL_ACTION_ACTOR_TYPE,
    ) -> GoalSnapshot:
        """Reopen the latest terminal goal for a conversation."""
        now = utc_now_naive()
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                goal = await GoalService._fetch_latest_unarchived_goal_for_update(session, conversation_id)
                if goal.status not in GOAL_TERMINAL_STATUSES:
                    raise GoalServiceError(f"Cannot reopen goal {goal.id} while it is {goal.status}")

                next_version = goal.version + 1
                updated_goal = await GoalService._reopen_goal_run(
                    session,
                    goal=goal,
                    version=next_version,
                    status_message=status_message,
                    now=now,
                )
                event_sequence = await GoalService._append_event(
                    session,
                    event_type="reopened",
                    goal_id=goal.id,
                    conversation_id=goal.conversation_id,
                    actor_type=triggered_by_type,
                    actor_id=triggered_by_id,
                    from_status=goal.status,
                    to_status="in_progress",
                    from_version=goal.version,
                    to_version=next_version,
                    source_event_id=None,
                    idempotency_key=None,
                    payload={"status_message": status_message},
                    evidence=evidence,
                    now=now,
                )
                await GoalService._refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal.id,
                    status=updated_goal.status,
                    version=updated_goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
                await GoalService._project_goal_attention_marker(
                    session,
                    goal=updated_goal,
                    now=now,
                )
                snapshot = await GoalService._fetch_snapshot(session, goal.id)
                after_state = await GoalService._capture_transition_state(session, goal.id, snapshot=snapshot)
                await session.commit()
                _log_goal_state_change(
                    "Reopened conversation goal",
                    event="goal_reopened",
                    goal_id=goal.id,
                    conversation_id=goal.conversation_id,
                    status=snapshot.goal.status,
                    version=snapshot.goal.version,
                    event_sequence=event_sequence,
                    data={
                        "from_status": goal.status,
                        "triggered_by_type": triggered_by_type,
                        "triggered_by_id": triggered_by_id,
                    },
                )
                await GoalService._write_goal_transition_event(
                    event_type="reopened",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                await notify_conversation_stream_changed(goal.conversation_id)
                await enqueue_goal_progress_follow_up(
                    snapshot=snapshot,
                    reason_key="reopened",
                    run_user_id=run_user_id,
                )
                return snapshot
        except (GoalNotFoundError, GoalServiceError):
            raise
        except SQLAlchemyError as exc:
            logger.error(f"Failed to reopen goal for conversation {conversation_id}: {exc}", exc_info=True)
            raise

    @staticmethod
    async def update_goal_criteria(
        goal_id: str,
        *,
        expected_version: int,
        triggered_by_id: str | None,
        summary: str,
        added_criteria: Sequence[GoalCriterionDraft] = (),
        criterion_updates: Sequence[GoalCriterionUpdate] = (),
        evidence: Sequence[GoalEvidence] = (),
        idempotency_key: str | None = None,
    ) -> GoalSnapshot:
        """Add or update criteria without rewriting the goal lifecycle status."""
        if not added_criteria and not criterion_updates:
            raise GoalServiceError("criteria update must add or update at least one criterion")
        now = utc_now_naive()
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                goal = await GoalService._fetch_goal_for_update(session, goal_id)
                if goal.archived_at is not None:
                    raise GoalServiceError("Archived goals cannot be updated")
                if goal.status not in GOAL_ACTIVE_STATUSES:
                    raise GoalServiceError(f"Cannot update criteria while goal {goal.id} is {goal.status}")
                if idempotency_key is not None and await GoalService._has_event_idempotency_key(
                    session,
                    goal_id=goal_id,
                    idempotency_key=idempotency_key,
                ):
                    snapshot = await GoalService._fetch_snapshot(session, goal_id)
                    await session.commit()
                    return snapshot
                if goal.version != expected_version:
                    raise GoalVersionConflictError(goal_id, expected_version, goal.version)

                criteria = await GoalService._fetch_criteria_for_update(session, goal_id)
                criteria_by_id = {criterion.id: criterion for criterion in criteria}
                for criterion_update in criterion_updates:
                    if criterion_update.criterion_id not in criteria_by_id:
                        raise GoalServiceError(
                            f"Criterion {criterion_update.criterion_id} does not belong to goal {goal_id}"
                        )

                next_ordinal = max((criterion.ordinal for criterion in criteria), default=-1) + 1
                inserted_criteria = await GoalService._insert_criteria(
                    session,
                    goal_id=goal_id,
                    criteria=added_criteria,
                    start_ordinal=next_ordinal,
                    now=now,
                )
                added_payload = [
                    {
                        "criterion_id": criterion.id,
                        "title": criterion.title,
                        "ordinal": criterion.ordinal,
                    }
                    for criterion in inserted_criteria
                ]

                await GoalService._apply_criterion_updates(
                    session,
                    criteria=criteria,
                    updates=criterion_updates,
                    now=now,
                )

                next_version = goal.version + 1
                updated_goal = await GoalService._bump_goal_version_for_criteria_update(
                    session,
                    goal=goal,
                    version=next_version,
                    summary=summary,
                    now=now,
                )
                event_payload: dict[str, Any] = {"summary": summary}
                if added_payload:
                    event_payload["criteria_added"] = added_payload
                criterion_update_payload = _criterion_update_payload(criterion_updates)
                if criterion_update_payload:
                    event_payload["criterion_updates"] = criterion_update_payload
                event_sequence = await GoalService._append_event(
                    session,
                    event_type="criteria_updated",
                    goal_id=goal_id,
                    conversation_id=goal.conversation_id,
                    actor_type="agent",
                    actor_id=triggered_by_id,
                    from_status=goal.status,
                    to_status=goal.status,
                    from_version=goal.version,
                    to_version=next_version,
                    source_event_id=None,
                    idempotency_key=idempotency_key,
                    payload=event_payload,
                    evidence=evidence,
                    now=now,
                )
                await GoalService._refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal_id,
                    status=updated_goal.status,
                    version=updated_goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
                await GoalService._project_goal_attention_marker(
                    session,
                    goal=updated_goal,
                    now=now,
                    resolve_when_absent=False,
                )
                snapshot = await GoalService._fetch_snapshot(session, goal_id)
                after_state = await GoalService._capture_transition_state(session, goal_id, snapshot=snapshot)
                await session.commit()
                _log_goal_state_change(
                    "Updated goal criteria",
                    event="goal_criteria_updated",
                    goal_id=goal_id,
                    conversation_id=goal.conversation_id,
                    status=snapshot.goal.status,
                    version=snapshot.goal.version,
                    event_sequence=event_sequence,
                    data={
                        "criteria_added_count": len(added_payload),
                        "criteria_update_count": len(criterion_updates),
                        "triggered_by_id": triggered_by_id,
                    },
                )
                await GoalService._write_goal_transition_event(
                    event_type="criteria_updated",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                await notify_conversation_stream_changed(goal.conversation_id)
                return snapshot
        except (GoalNotFoundError, GoalServiceError, GoalVersionConflictError):
            raise
        except SQLAlchemyError as exc:
            logger.error(f"Failed to update criteria for goal {goal_id}: {exc}", exc_info=True)
            raise

    @staticmethod
    async def update_goal_details(goal_id: str, payload: GoalDetailsUpdate) -> GoalSnapshot:
        """Update objective, deadline, or definition metadata without changing lifecycle status."""
        if payload.actor_type != "user":
            reject_reserved_goal_autonomy_metadata(payload.metadata)
        _reject_attention_reminder_metadata(payload.metadata)
        now = utc_now_naive()
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                goal = await GoalService._fetch_goal_for_update(session, goal_id)
                if goal.archived_at is not None:
                    raise GoalServiceError("Archived goals cannot be updated")
                if goal.status not in GOAL_OPEN_STATUS_VALUES:
                    raise GoalServiceError(f"Cannot update details while goal {goal.id} is {goal.status}")
                if payload.idempotency_key is not None and await GoalService._has_event_idempotency_key(
                    session,
                    goal_id=goal_id,
                    idempotency_key=payload.idempotency_key,
                ):
                    snapshot = await GoalService._fetch_snapshot(session, goal_id)
                    await session.commit()
                    return snapshot
                if goal.version != payload.expected_version:
                    raise GoalVersionConflictError(goal_id, payload.expected_version, goal.version)

                next_version = goal.version + 1
                next_objective = payload.objective or goal.objective
                next_deadline_at = goal.deadline_at
                if payload.clear_deadline:
                    next_deadline_at = None
                elif payload.deadline_at is not None:
                    next_deadline_at = payload.deadline_at
                next_metadata = merge_json_objects(goal.extra_metadata, payload.metadata)
                result = await session.execute(
                    sa.text(
                        """
                        UPDATE goal_runs
                        SET objective = :objective,
                            deadline_at = :deadline_at,
                            version = :version,
                            current_summary = :current_summary,
                            extra_metadata = CAST(:extra_metadata AS jsonb),
                            updated_at = :updated_at
                        WHERE id = :goal_id
                        RETURNING *
                        """
                    ),
                    {
                        "goal_id": goal_id,
                        "objective": next_objective,
                        "deadline_at": next_deadline_at,
                        "version": next_version,
                        "current_summary": payload.summary,
                        "extra_metadata": _json_dumps(next_metadata),
                        "updated_at": now,
                    },
                )
                updated_goal = GoalService._goal_from_row(result.mappings().one())

                updates: dict[str, Any] = {}
                if payload.objective is not None:
                    updates["objective"] = payload.objective
                if payload.clear_deadline or payload.deadline_at is not None:
                    updates["deadline_at"] = next_deadline_at.isoformat() if next_deadline_at is not None else None
                if payload.metadata:
                    updates["metadata"] = payload.metadata

                event_sequence = await GoalService._append_event(
                    session,
                    event_type="details_updated",
                    goal_id=goal_id,
                    conversation_id=goal.conversation_id,
                    actor_type=payload.actor_type,
                    actor_id=payload.actor_id,
                    from_status=goal.status,
                    to_status=goal.status,
                    from_version=goal.version,
                    to_version=next_version,
                    source_event_id=None,
                    idempotency_key=payload.idempotency_key,
                    payload={"summary": payload.summary, "updates": updates},
                    evidence=[],
                    now=now,
                )
                await GoalService._refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal_id,
                    status=updated_goal.status,
                    version=updated_goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
                await GoalService._project_goal_attention_marker(
                    session,
                    goal=updated_goal,
                    now=now,
                    resolve_when_absent=False,
                )
                snapshot = await GoalService._fetch_snapshot(session, goal_id)
                after_state = await GoalService._capture_transition_state(session, goal_id, snapshot=snapshot)
                await session.commit()
                _log_goal_state_change(
                    "Updated goal details",
                    event="goal_details_updated",
                    goal_id=goal_id,
                    conversation_id=goal.conversation_id,
                    status=snapshot.goal.status,
                    version=snapshot.goal.version,
                    event_sequence=event_sequence,
                    data={
                        "actor_type": payload.actor_type,
                        "actor_id": payload.actor_id,
                        "updated_fields": sorted(updates.keys()),
                    },
                )
                await GoalService._write_goal_transition_event(
                    event_type="details_updated",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                await notify_conversation_stream_changed(goal.conversation_id)
                return snapshot
        except (GoalNotFoundError, GoalServiceError, GoalVersionConflictError):
            raise
        except SQLAlchemyError as exc:
            logger.error(f"Failed to update details for goal {goal_id}: {exc}", exc_info=True)
            raise

    @staticmethod
    async def update_goal_journal(
        goal_id: str,
        *,
        expected_version: int,
        triggered_by_id: str | None,
        summary: str,
        journal: str,
        idempotency_key: str | None = None,
    ) -> GoalSnapshot:
        """Replace the compact working journal the agent should use on future goal turns."""
        if not isinstance(journal, str) or not journal or journal != journal.strip():
            raise GoalServiceError("journal must be a non-empty exact string")
        if len(journal) > GOAL_JOURNAL_MAX_CHARS:
            raise GoalServiceError(f"journal cannot exceed {GOAL_JOURNAL_MAX_CHARS} characters")
        if not isinstance(summary, str) or not summary or summary != summary.strip():
            raise GoalServiceError("summary must be a non-empty exact string")
        now = utc_now_naive()
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                goal = await GoalService._fetch_goal_for_update(session, goal_id)
                if goal.archived_at is not None:
                    raise GoalServiceError("Archived goals cannot update journal")
                if goal.status not in GOAL_ACTIVE_STATUSES:
                    raise GoalServiceError(f"Cannot update journal while goal {goal.id} is {goal.status}")
                if idempotency_key is not None and await GoalService._has_event_idempotency_key(
                    session,
                    goal_id=goal_id,
                    idempotency_key=idempotency_key,
                ):
                    snapshot = await GoalService._fetch_snapshot(session, goal_id)
                    await session.commit()
                    return snapshot
                if goal.version != expected_version:
                    raise GoalVersionConflictError(goal_id, expected_version, goal.version)

                next_version = goal.version + 1
                metadata = merge_json_objects(goal.extra_metadata, {GOAL_JOURNAL_METADATA_KEY: journal})
                result = await session.execute(
                    sa.text(
                        """
                        UPDATE goal_runs
                        SET version = :version,
                            extra_metadata = CAST(:extra_metadata AS jsonb),
                            updated_at = :updated_at
                        WHERE id = :goal_id
                        RETURNING *
                        """
                    ),
                    {
                        "goal_id": goal_id,
                        "version": next_version,
                        "extra_metadata": _json_dumps(metadata),
                        "updated_at": now,
                    },
                )
                updated_goal = GoalService._goal_from_row(result.mappings().one())
                event_sequence = await GoalService._append_event(
                    session,
                    event_type="journal_updated",
                    goal_id=goal_id,
                    conversation_id=goal.conversation_id,
                    actor_type="agent",
                    actor_id=triggered_by_id,
                    from_status=goal.status,
                    to_status=goal.status,
                    from_version=goal.version,
                    to_version=next_version,
                    source_event_id=None,
                    idempotency_key=idempotency_key,
                    payload={"summary": summary, "journal_length": len(journal)},
                    evidence=[],
                    now=now,
                )
                await GoalService._refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal_id,
                    status=updated_goal.status,
                    version=updated_goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
                await GoalService._project_goal_attention_marker(
                    session,
                    goal=updated_goal,
                    now=now,
                    resolve_when_absent=False,
                )
                snapshot = await GoalService._fetch_snapshot(session, goal_id)
                after_state = await GoalService._capture_transition_state(session, goal_id, snapshot=snapshot)
                await session.commit()
                _log_goal_state_change(
                    "Updated goal journal",
                    event="goal_journal_updated",
                    goal_id=goal_id,
                    conversation_id=goal.conversation_id,
                    status=snapshot.goal.status,
                    version=snapshot.goal.version,
                    event_sequence=event_sequence,
                    data={"triggered_by_id": triggered_by_id, "journal_length": len(journal)},
                )
                await GoalService._write_goal_transition_event(
                    event_type="journal_updated",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                await notify_conversation_stream_changed(goal.conversation_id)
                return snapshot
        except (GoalNotFoundError, GoalServiceError, GoalVersionConflictError):
            raise
        except SQLAlchemyError as exc:
            logger.error(f"Failed to update journal for goal {goal_id}: {exc}", exc_info=True)
            raise

    @staticmethod
    async def _transition_current_open_goal(
        conversation_id: str,
        *,
        user_id: str,
        event_type: GoalEventType,
        to_status: GoalRunStatus,
        allowed_statuses: frozenset[str],
        status_message: str,
        close_active_continuations: bool,
    ) -> GoalSnapshot:
        now = utc_now_naive()
        closed_continuations: list[GoalContinuationData] = []
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                goal = await GoalService._fetch_current_open_goal_for_update(session, conversation_id)
                if goal.status not in allowed_statuses:
                    raise GoalServiceError(f"Cannot {event_type} goal {goal.id} while it is {goal.status}")

                next_version = goal.version + 1
                updated_goal = await GoalService._update_goal_run(
                    session,
                    goal=goal,
                    status=to_status,
                    version=next_version,
                    summary=None,
                    status_message=status_message,
                    metadata={},
                    now=now,
                )
                if close_active_continuations:
                    closed_continuations = (
                        await GoalService._close_open_continuations(
                            session, goal_id=goal.id, status="cancelled", now=now
                        )
                        or []
                    )

                event_sequence = await GoalService._append_event(
                    session,
                    event_type=event_type,
                    goal_id=goal.id,
                    conversation_id=goal.conversation_id,
                    actor_type=_USER_GOAL_ACTION_ACTOR_TYPE,
                    actor_id=user_id,
                    from_status=goal.status,
                    to_status=to_status,
                    from_version=goal.version,
                    to_version=next_version,
                    source_event_id=None,
                    idempotency_key=None,
                    payload={"status_message": status_message},
                    evidence=[],
                    now=now,
                )
                await GoalService._refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal.id,
                    status=updated_goal.status,
                    version=updated_goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
                await GoalService._project_goal_attention_marker(session, goal=updated_goal, now=now)
                snapshot = await GoalService._fetch_snapshot(session, goal.id)
                after_state = await GoalService._capture_transition_state(session, goal.id, snapshot=snapshot)
                await session.commit()
                _log_goal_state_change(
                    "Updated conversation goal lifecycle",
                    event=f"goal_{event_type}",
                    goal_id=goal.id,
                    conversation_id=goal.conversation_id,
                    status=snapshot.goal.status,
                    version=snapshot.goal.version,
                    event_sequence=event_sequence,
                    data={
                        "from_status": goal.status,
                        "to_status": to_status,
                        "actor_type": _USER_GOAL_ACTION_ACTOR_TYPE,
                        "actor_id": user_id,
                    },
                )
                await GoalService._write_goal_transition_event(
                    event_type=event_type,
                    after=after_state,
                    event_sequence=event_sequence,
                )
                await notify_conversation_stream_changed(goal.conversation_id)
                await GoalService._cancel_transports_for_closed_continuations(
                    closed_continuations,
                    reason=f"AgentFlow goal {event_type}.",
                )
                return snapshot
        except (GoalNotFoundError, GoalServiceError):
            raise
        except SQLAlchemyError as exc:
            logger.error(
                f"Failed to {event_type} goal for conversation {conversation_id}: {exc}",
                exc_info=True,
            )
            raise

    @staticmethod
    async def try_mark_goal_reminder_injected(goal_id: str, *, message_count: int, interval: int) -> bool:
        """Atomically mark a due prompt reminder for an active goal.

        The reminder itself is transient prompt steering. Only the cadence
        counter is persisted so concurrent turns do not duplicate reminders.
        """
        if message_count < 0:
            raise ValueError("message_count must be non-negative")
        if interval <= 0:
            return False

        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    f"""
                    SELECT extra_metadata
                    FROM goal_runs
                    WHERE id = :goal_id
                      AND {_ACTIVE_GOAL_WHERE_SQL}
                    FOR UPDATE
                    """
                ),
                {
                    "goal_id": goal_id,
                },
            )
            row = result.mappings().one_or_none()
            if row is None:
                await session.commit()
                return False

            metadata = _json_object_from_db(row.get("extra_metadata"), "goal_runs.extra_metadata")
            last_message_count = metadata.get(GOAL_REMINDER_LAST_MESSAGE_COUNT_KEY)
            if isinstance(last_message_count, bool) or not isinstance(last_message_count, int):
                metadata[GOAL_REMINDER_LAST_MESSAGE_COUNT_KEY] = message_count
                due = False
                metadata_changed = True
            else:
                due = message_count - last_message_count >= interval
                if due:
                    metadata[GOAL_REMINDER_LAST_MESSAGE_COUNT_KEY] = message_count
                metadata_changed = due

            if metadata_changed:
                await session.execute(
                    sa.text(
                        """
                        UPDATE goal_runs
                        SET extra_metadata = CAST(:extra_metadata AS jsonb)
                        WHERE id = :goal_id
                        """
                    ),
                    {
                        "goal_id": goal_id,
                        "extra_metadata": _json_dumps(metadata),
                    },
                )
            await session.commit()
            return due

    @staticmethod
    async def create_continuation(payload: GoalContinuationCreate) -> GoalContinuationData:
        reject_reserved_goal_autonomy_metadata(payload.metadata)
        now = utc_now_naive()
        continuation_id = _new_id(_CONTINUATION_ID_PREFIX)
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                goal = await GoalService._fetch_goal_for_update(session, payload.goal_id)
                if goal.archived_at is not None or goal.status not in GOAL_ACTIVE_STATUSES:
                    raise GoalServiceError(f"Cannot create a continuation while goal {goal.id} is {goal.status}")

                if payload.idempotency_key is not None:
                    existing = await GoalService._fetch_continuation_by_idempotency_key(
                        session,
                        goal_id=goal.id,
                        idempotency_key=payload.idempotency_key,
                    )
                    if existing is not None:
                        if existing.status not in GOAL_ACTIVE_CONTINUATION_STATUS_VALUES:
                            raise GoalServiceError(
                                f"Goal continuation {existing.id} already exists but is {existing.status}"
                            )
                        await session.commit()
                        return existing

                result = await session.execute(
                    sa.text(
                        """
                        INSERT INTO goal_continuations (
                            id,
                            goal_id,
                            conversation_id,
                            goal_version,
                            status,
                            summary,
                            workflow_id,
                            workflow_run_id,
                            wait_kind,
                            expected_fire_at,
                            health_check_at,
                            expected_event,
                            idempotency_key,
                            extra_metadata,
                            created_at,
                            updated_at
                        )
                        VALUES (
                            :id,
                            :goal_id,
                            :conversation_id,
                            :goal_version,
                            'active',
                            :summary,
                            :workflow_id,
                            :workflow_run_id,
                            :wait_kind,
                            :expected_fire_at,
                            :health_check_at,
                            CAST(:expected_event AS jsonb),
                            :idempotency_key,
                            CAST(:extra_metadata AS jsonb),
                            :created_at,
                            :updated_at
                        )
                        RETURNING *
                        """
                    ),
                    {
                        "id": continuation_id,
                        "goal_id": goal.id,
                        "conversation_id": goal.conversation_id,
                        "goal_version": goal.version,
                        "summary": payload.summary,
                        "workflow_id": payload.workflow_id,
                        "workflow_run_id": payload.workflow_run_id,
                        "wait_kind": payload.wait_kind,
                        "expected_fire_at": payload.expected_fire_at,
                        "health_check_at": payload.health_check_at,
                        "expected_event": _json_dumps(payload.expected_event),
                        "idempotency_key": payload.idempotency_key,
                        "extra_metadata": _json_dumps(payload.metadata),
                        "created_at": now,
                        "updated_at": now,
                    },
                )
                continuation = GoalService._continuation_from_row(result.mappings().one())
                event_payload: dict[str, Any] = {
                    "continuation_id": continuation.id,
                    "summary": continuation.summary,
                }
                if continuation.workflow_id is not None:
                    event_payload["workflow_id"] = continuation.workflow_id
                if continuation.workflow_run_id is not None:
                    event_payload["workflow_run_id"] = continuation.workflow_run_id
                if continuation.wait_kind is not None:
                    event_payload["wait_kind"] = continuation.wait_kind
                if continuation.expected_fire_at is not None:
                    event_payload["expected_fire_at"] = continuation.expected_fire_at.isoformat()
                if continuation.health_check_at is not None:
                    event_payload["health_check_at"] = continuation.health_check_at.isoformat()
                if continuation.expected_event:
                    event_payload["expected_event"] = continuation.expected_event
                if continuation.extra_metadata:
                    event_payload["metadata"] = continuation.extra_metadata
                event_sequence = await GoalService._append_event(
                    session,
                    event_type="continuation_started",
                    goal_id=goal.id,
                    conversation_id=goal.conversation_id,
                    actor_type=payload.actor_type,
                    actor_id=payload.actor_id,
                    from_status=None,
                    to_status=None,
                    from_version=goal.version,
                    to_version=goal.version,
                    source_event_id=continuation.workflow_run_id,
                    idempotency_key=None,
                    payload=event_payload,
                    evidence=[],
                    now=now,
                )
                await GoalService._refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal.id,
                    status=goal.status,
                    version=goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
                after_state = await GoalService._capture_transition_state(session, goal.id)
                await session.commit()
                _log_goal_state_change(
                    "Started goal continuation",
                    event="goal_continuation_started",
                    goal_id=goal.id,
                    conversation_id=goal.conversation_id,
                    status=goal.status,
                    version=goal.version,
                    event_sequence=event_sequence,
                    data={
                        "continuation_id": continuation.id,
                        "workflow_id": continuation.workflow_id,
                        "workflow_run_id": continuation.workflow_run_id,
                    },
                )
                await GoalService._write_goal_transition_event(
                    event_type="continuation_started",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                await notify_conversation_stream_changed(goal.conversation_id)
                return continuation
        except (GoalNotFoundError, GoalServiceError):
            raise
        except SQLAlchemyError as exc:
            logger.error(f"Failed to create continuation for goal {payload.goal_id}: {exc}", exc_info=True)
            raise

    @staticmethod
    async def list_continuations(goal_id: str, *, limit: int = 20) -> list[GoalContinuationData]:
        if limit <= 0 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    """
                    SELECT *
                    FROM goal_continuations
                    WHERE goal_id = :goal_id
                    ORDER BY
                        CASE WHEN status IN ('active') THEN 0 ELSE 1 END,
                        updated_at DESC,
                        created_at DESC
                    LIMIT :limit
                    """
                ),
                {"goal_id": goal_id, "limit": limit},
            )
            return [GoalService._continuation_from_row(row) for row in result.mappings().all()]

    @staticmethod
    async def get_continuation(continuation_id: str) -> GoalContinuationData:
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    """
                    SELECT *
                    FROM goal_continuations
                    WHERE id = :continuation_id
                    """
                ),
                {"continuation_id": continuation_id},
            )
            row = result.mappings().one_or_none()
            if row is None:
                raise GoalNotFoundError(f"Continuation {continuation_id} not found")
            return GoalService._continuation_from_row(row)

    @staticmethod
    async def close_continuation(
        continuation_id: str,
        *,
        status: GoalContinuationStatus,
        actor_type: GoalActorType,
        actor_id: str,
    ) -> GoalContinuationData | None:
        """Close one active continuation after its external owner fails or is cancelled."""
        _validate_continuation_actor(actor_type, actor_id)
        if status not in {"cancelled", "failed"}:
            raise GoalServiceError("continuation close status must be 'cancelled' or 'failed'")
        now = utc_now_naive()
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                existing = await GoalService._fetch_continuation_for_update(session, continuation_id)
                after_state: GoalTransitionState | None = None
                continuation = await GoalService._close_continuation(
                    session,
                    continuation_id=continuation_id,
                    status=status,
                    now=now,
                )
                if continuation is not None:
                    goal = await GoalService._fetch_goal_for_update(session, continuation.goal_id)
                    event_sequence = await GoalService._append_continuation_closed_event(
                        session,
                        goal=goal,
                        continuation=continuation,
                        previous_status=existing.status,
                        actor_type=actor_type,
                        actor_id=actor_id,
                        now=now,
                    )
                    await GoalService._refresh_conversation_goal_summary(
                        session,
                        conversation_id=continuation.conversation_id,
                        goal_id=continuation.goal_id,
                        status=goal.status,
                        version=goal.version,
                        event_sequence=event_sequence,
                        now=now,
                    )
                    after_state = await GoalService._capture_transition_state(session, continuation.goal_id)
                await session.commit()
                if continuation is not None:
                    _log_goal_state_change(
                        "Closed goal continuation",
                        event="goal_continuation_closed",
                        goal_id=continuation.goal_id,
                        conversation_id=continuation.conversation_id,
                        status=goal.status,
                        version=goal.version,
                        event_sequence=event_sequence,
                        data={
                            "continuation_id": continuation.id,
                            "previous_status": existing.status,
                            "continuation_status": continuation.status,
                        },
                    )
                    await GoalService._write_goal_transition_event(
                        event_type="continuation_closed",
                        after=after_state,
                        event_sequence=event_sequence,
                    )
                    await notify_conversation_stream_changed(continuation.conversation_id)
                    await GoalService._cancel_transports_for_closed_continuations(
                        [continuation],
                        reason=f"AgentFlow goal continuation {status}.",
                    )
                return continuation
        except GoalServiceError:
            raise
        except SQLAlchemyError as exc:
            logger.error(f"Failed to close goal continuation {continuation_id}: {exc}", exc_info=True)
            raise

    @staticmethod
    async def record_continuation_workflow_link(
        continuation_id: str,
        *,
        workflow_id: str,
        workflow_run_id: str,
    ) -> GoalContinuationData:
        """Persist both external workflow ids returned by a generated primitive."""
        if not isinstance(workflow_id, str) or not workflow_id or workflow_id != workflow_id.strip():
            raise GoalServiceError("workflow_id must be a non-empty exact string")
        if not isinstance(workflow_run_id, str) or not workflow_run_id or workflow_run_id != workflow_run_id.strip():
            raise GoalServiceError("workflow_run_id must be a non-empty exact string")
        now = utc_now_naive()
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                result = await session.execute(
                    sa.text(
                        f"""
                        UPDATE goal_continuations
                        SET workflow_id = :workflow_id,
                            workflow_run_id = :workflow_run_id,
                            updated_at = :updated_at
                        WHERE id = :continuation_id
                          AND status IN {_ACTIVE_CONTINUATION_STATUS_SQL}
                          AND (workflow_id IS NULL OR workflow_id = :workflow_id)
                          AND (workflow_run_id IS NULL OR workflow_run_id = :workflow_run_id)
                        RETURNING *
                        """
                    ),
                    {
                        "continuation_id": continuation_id,
                        "workflow_id": workflow_id,
                        "workflow_run_id": workflow_run_id,
                        "updated_at": now,
                    },
                )
                row = result.mappings().one_or_none()
                if row is None:
                    raise GoalServiceError(
                        f"Continuation {continuation_id} is not active or already has a different workflow link"
                    )
                continuation = GoalService._continuation_from_row(row)
                await session.commit()
                return continuation
        except GoalServiceError:
            raise
        except SQLAlchemyError as exc:
            logger.error(
                f"Failed to record workflow link for goal continuation {continuation_id}: {exc}",
                exc_info=True,
            )
            raise

    @staticmethod
    async def record_continuation_request(
        continuation_id: str,
        payload: GoalContinuationRequest,
        *,
        goal_id: str,
        wake_reason: WakeReason,
    ) -> GoalContinuationRequestRecord:
        now = utc_now_naive()
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                mutation = await GoalService._record_continuation_request_in_session(
                    session,
                    continuation_id=continuation_id,
                    payload=payload,
                    goal_id=goal_id,
                    now=now,
                    feature_enabled=True,
                    wake_reason=wake_reason,
                )
                await session.commit()
        except (GoalNotFoundError, GoalServiceError):
            raise
        except SQLAlchemyError as exc:
            logger.error(f"Failed to record request for goal continuation {continuation_id}: {exc}", exc_info=True)
            raise
        await GoalService._publish_continuation_request_commit(mutation)
        if mutation.closed_continuation is not None:
            await GoalService._cancel_transports_for_closed_continuations(
                [mutation.closed_continuation],
                reason="AgentFlow goal wait completed.",
            )
        return mutation.record

    @staticmethod
    async def record_continuation_request_and_enqueue_follow_up(
        continuation_id: str,
        payload: GoalContinuationRequest,
        *,
        feature_enabled: bool,
        goal_id: str,
        wake_reason: WakeReason,
        winning_timer_job_id: str | None = None,
    ) -> GoalContinuationRequestRecord:
        """Record the callback and enqueue its follow-up in one database transaction."""
        now = utc_now_naive()
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                try:
                    mutation = await GoalService._record_continuation_request_in_session(
                        session,
                        continuation_id=continuation_id,
                        payload=payload,
                        goal_id=goal_id,
                        now=now,
                        feature_enabled=feature_enabled,
                        wake_reason=wake_reason,
                    )
                    if mutation.record.should_run_follow_up:
                        owner_user_id = mutation.record.snapshot.goal.created_by_user_id
                        if not owner_user_id:
                            raise GoalServiceError("Goal continuation follow-up requires a goal owner.")
                        try:
                            from framework.services.goal_continuation_jobs import enqueue_goal_continuation_follow_up

                            await enqueue_goal_continuation_follow_up(
                                mutation.record,
                                session=session,
                                user_id=owner_user_id,
                            )
                        except Exception as exc:  # noqa: BLE001 - rollback the callback with the queued follow-up.
                            logger.error(
                                "Goal continuation follow-up enqueue failed before callback commit",
                                event="goal_continuation_follow_up_enqueue_failed",
                                data={
                                    "goal_id": mutation.record.snapshot.goal.id,
                                    "conversation_id": mutation.record.snapshot.goal.conversation_id,
                                    "continuation_id": mutation.record.continuation_id,
                                    "event_type": mutation.record.event_type,
                                    "source_event_id": mutation.record.source_event_id,
                                },
                                conversation_id=mutation.record.snapshot.goal.conversation_id,
                                exc_info=True,
                            )
                            raise GoalContinuationFollowUpEnqueueError(
                                "Goal continuation follow-up could not be queued."
                            ) from exc
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise
        except (GoalContinuationFollowUpEnqueueError, GoalNotFoundError, GoalServiceError):
            raise
        except SQLAlchemyError as exc:
            logger.error(
                f"Failed to record request for goal continuation {continuation_id}: {exc}",
                exc_info=True,
            )
            raise
        await GoalService._publish_continuation_request_commit(mutation)
        if mutation.closed_continuation is not None:
            await GoalService._cancel_transports_for_closed_continuations(
                [mutation.closed_continuation],
                reason="AgentFlow goal wait completed.",
                winning_timer_job_id=winning_timer_job_id,
            )
        return mutation.record

    @staticmethod
    async def _record_continuation_request_in_session(
        session: Any,
        *,
        continuation_id: str,
        payload: GoalContinuationRequest,
        goal_id: str,
        now: datetime,
        feature_enabled: bool,
        wake_reason: WakeReason,
    ) -> _GoalContinuationRequestMutation:
        # Serializes callback event decisions for this continuation; same-key retries can still re-run
        # the follow-up if a prior recorded callback failed after commit.
        continuation = await GoalService._fetch_continuation_for_update(session, continuation_id)
        goal = await GoalService._fetch_goal_for_update(session, continuation.goal_id)
        if goal.id != goal_id or goal.conversation_id != continuation.conversation_id:
            raise GoalNotFoundError(f"Continuation {continuation_id} not found")

        existing_event = await GoalService._fetch_event_by_idempotency_key(
            session,
            goal_id=goal.id,
            idempotency_key=payload.idempotency_key,
        )
        if existing_event is not None:
            existing_actor_id = _validate_continuation_actor(existing_event.actor_type, existing_event.actor_id)
            continuation_status = continuation.status
            event_sequence: int | None = None
            closed_continuation: GoalContinuationData | None = None
            if existing_event.event_type == "continuation_requested":
                completed = await GoalService._mark_continuation_completed(
                    session,
                    continuation_id=continuation.id,
                    now=now,
                )
                if completed is not None:
                    closed_continuation = completed
                    continuation_status = completed.status
                    event_sequence = await GoalService._append_continuation_closed_event(
                        session,
                        goal=goal,
                        continuation=completed,
                        previous_status=continuation.status,
                        actor_type=existing_event.actor_type,
                        actor_id=existing_actor_id,
                        now=now,
                    )
                    await GoalService._refresh_conversation_goal_summary(
                        session,
                        conversation_id=goal.conversation_id,
                        goal_id=goal.id,
                        status=goal.status,
                        version=goal.version,
                        event_sequence=event_sequence,
                        now=now,
                    )
            snapshot = await GoalService._fetch_snapshot(session, goal.id)
            after_state = await GoalService._capture_transition_state(session, goal.id, snapshot=snapshot)
            existing_payload = existing_event.payload
            existing_summary = existing_payload.get("summary")
            existing_metadata = existing_payload.get("metadata")
            return _GoalContinuationRequestMutation(
                record=GoalContinuationRequestRecord(
                    snapshot=snapshot,
                    continuation_id=continuation.id,
                    idempotency_key=payload.idempotency_key,
                    event_type=existing_event.event_type,
                    summary=existing_summary if isinstance(existing_summary, str) else payload.summary,
                    source_event_id=existing_event.source_event_id,
                    actor_type=existing_event.actor_type,
                    actor_id=existing_actor_id,
                    metadata=existing_metadata if isinstance(existing_metadata, dict) else payload.metadata,
                    continuation_status=continuation_status,
                    duplicate=True,
                ),
                event_sequence=event_sequence,
                closed_continuation=closed_continuation,
                transition_event_type=_continuation_request_transition_event_type(closed_continuation, None),
                after_state=after_state,
            )

        from framework.services.goal_wake import continuation_wake_event_type

        event_type, ignore_reason = continuation_wake_event_type(
            goal=goal,
            continuation=continuation,
            payload=payload,
            reason=wake_reason,
            feature_enabled=feature_enabled,
        )
        event_payload: dict[str, Any] = {"continuation_id": continuation.id}
        if payload.summary is not None:
            event_payload["summary"] = payload.summary
        if payload.metadata:
            event_payload["metadata"] = payload.metadata
        if event_type == "continuation_ignored":
            event_payload["reason"] = ignore_reason

        actor_id = _validate_continuation_actor(
            payload.actor_type,
            payload.actor_id or continuation.workflow_run_id or continuation.workflow_id,
        )
        event_sequence = await GoalService._append_event(
            session,
            event_type=event_type,
            goal_id=goal.id,
            conversation_id=goal.conversation_id,
            actor_type=payload.actor_type,
            actor_id=actor_id,
            from_status=None,
            to_status=None,
            from_version=goal.version,
            to_version=goal.version,
            source_event_id=payload.source_event_id,
            idempotency_key=payload.idempotency_key,
            payload=event_payload,
            evidence=[],
            now=now,
        )
        continuation_status = continuation.status
        closed_continuation: GoalContinuationData | None = None
        if event_type == "continuation_requested":
            completed = await GoalService._mark_continuation_completed(
                session,
                continuation_id=continuation.id,
                now=now,
            )
            if completed is not None:
                closed_continuation = completed
                continuation_status = completed.status
                event_sequence = await GoalService._append_continuation_closed_event(
                    session,
                    goal=goal,
                    continuation=completed,
                    previous_status=continuation.status,
                    actor_type=payload.actor_type,
                    actor_id=actor_id,
                    now=now,
                )
        if goal.archived_at is None:
            await GoalService._refresh_conversation_goal_summary(
                session,
                conversation_id=goal.conversation_id,
                goal_id=goal.id,
                status=goal.status,
                version=goal.version,
                event_sequence=event_sequence,
                now=now,
            )
        snapshot = await GoalService._fetch_snapshot(session, goal.id)
        after_state = await GoalService._capture_transition_state(session, goal.id, snapshot=snapshot)
        return _GoalContinuationRequestMutation(
            record=GoalContinuationRequestRecord(
                snapshot=snapshot,
                continuation_id=continuation.id,
                idempotency_key=payload.idempotency_key,
                event_type=event_type,
                summary=payload.summary,
                source_event_id=payload.source_event_id,
                actor_type=payload.actor_type,
                actor_id=actor_id,
                metadata=payload.metadata,
                continuation_status=continuation_status,
            ),
            event_sequence=event_sequence,
            closed_continuation=closed_continuation,
            transition_event_type=_continuation_request_transition_event_type(closed_continuation, event_type),
            after_state=after_state,
        )

    @staticmethod
    async def _publish_continuation_request_commit(mutation: _GoalContinuationRequestMutation) -> None:
        if mutation.event_sequence is None:
            return
        record = mutation.record
        snapshot = record.snapshot
        _log_goal_state_change(
            "Recorded goal continuation callback",
            event="goal_continuation_callback_recorded",
            goal_id=snapshot.goal.id,
            conversation_id=snapshot.goal.conversation_id,
            status=snapshot.goal.status,
            version=snapshot.goal.version,
            event_sequence=mutation.event_sequence,
            data={
                "continuation_id": record.continuation_id,
                "callback_event_type": record.event_type,
                "continuation_status": record.continuation_status,
            },
        )
        if mutation.transition_event_type is not None:
            await GoalService._write_goal_transition_event(
                event_type=mutation.transition_event_type,
                after=mutation.after_state,
                event_sequence=mutation.event_sequence,
            )
        await notify_conversation_stream_changed(snapshot.goal.conversation_id)

    @staticmethod
    async def get_continuation_request_record(
        continuation_id: str,
        *,
        idempotency_key: str,
    ) -> GoalContinuationRequestRecord:
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                continuation = await GoalService._fetch_continuation_for_update(session, continuation_id)
                goal = await GoalService._fetch_goal_for_update(session, continuation.goal_id)
                if goal.conversation_id != continuation.conversation_id:
                    raise GoalNotFoundError(f"Continuation {continuation_id} not found")
                event = await GoalService._fetch_event_by_idempotency_key(
                    session,
                    goal_id=goal.id,
                    idempotency_key=idempotency_key,
                )
                if event is None:
                    raise GoalNotFoundError(
                        f"Continuation request {idempotency_key!r} for continuation {continuation_id!r} not found"
                    )
                snapshot = await GoalService._fetch_snapshot(session, goal.id)
                await session.commit()
        except (GoalNotFoundError, GoalServiceError):
            raise
        except SQLAlchemyError as exc:
            logger.error(
                f"Failed to fetch request for goal continuation {continuation_id}: {exc}",
                exc_info=True,
            )
            raise

        event_payload = event.payload
        actor_id = _validate_continuation_actor(event.actor_type, event.actor_id)
        summary = event_payload.get("summary")
        metadata = event_payload.get("metadata")
        return GoalContinuationRequestRecord(
            snapshot=snapshot,
            continuation_id=continuation.id,
            idempotency_key=idempotency_key,
            event_type=event.event_type,
            summary=summary if isinstance(summary, str) else None,
            source_event_id=event.source_event_id,
            actor_type=event.actor_type,
            actor_id=actor_id,
            metadata=metadata if isinstance(metadata, dict) else None,
            continuation_status=continuation.status,
        )

    @staticmethod
    async def complete_continuation(
        continuation_id: str,
        *,
        actor_type: GoalActorType,
        actor_id: str,
    ) -> GoalContinuationData | None:
        """Mark an active continuation handled after its follow-up run checkpoints the goal."""
        _validate_continuation_actor(actor_type, actor_id)
        now = utc_now_naive()
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                existing = await GoalService._fetch_continuation_for_update(session, continuation_id)
                after_state: GoalTransitionState | None = None
                continuation = await GoalService._mark_continuation_completed(
                    session,
                    continuation_id=continuation_id,
                    now=now,
                )
                if continuation is not None:
                    goal = await GoalService._fetch_goal_for_update(session, continuation.goal_id)
                    event_sequence = await GoalService._append_continuation_closed_event(
                        session,
                        goal=goal,
                        continuation=continuation,
                        previous_status=existing.status,
                        actor_type=actor_type,
                        actor_id=actor_id,
                        now=now,
                    )
                    await GoalService._refresh_conversation_goal_summary(
                        session,
                        conversation_id=continuation.conversation_id,
                        goal_id=continuation.goal_id,
                        status=goal.status,
                        version=goal.version,
                        event_sequence=event_sequence,
                        now=now,
                    )
                    after_state = await GoalService._capture_transition_state(session, continuation.goal_id)
                await session.commit()
                if continuation is not None:
                    _log_goal_state_change(
                        "Completed goal continuation",
                        event="goal_continuation_completed",
                        goal_id=continuation.goal_id,
                        conversation_id=continuation.conversation_id,
                        status=goal.status,
                        version=goal.version,
                        event_sequence=event_sequence,
                        data={
                            "continuation_id": continuation.id,
                            "previous_status": existing.status,
                            "continuation_status": continuation.status,
                        },
                    )
                    await GoalService._write_goal_transition_event(
                        event_type="continuation_closed",
                        after=after_state,
                        event_sequence=event_sequence,
                    )
                    await notify_conversation_stream_changed(continuation.conversation_id)
                return continuation
        except SQLAlchemyError as exc:
            logger.error(f"Failed to complete goal continuation {continuation_id}: {exc}", exc_info=True)
            raise

    @staticmethod
    async def record_drift_flag(
        goal_id: str,
        *,
        expected_version: int,
        summary: str,
        findings: list[GoalTurnReviewFinding],
        source_event_id: str,
        idempotency_key: str,
    ) -> None:
        if not summary or summary != summary.strip():
            raise GoalServiceError("Goal drift summary must be non-empty without surrounding whitespace")
        if not findings:
            raise GoalServiceError("Goal drift findings cannot be empty")
        finding_payloads = [finding.model_dump(mode="json") for finding in findings]

        now = utc_now_naive()
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                goal = await GoalService._fetch_goal_for_update(session, goal_id)
                if await GoalService._has_event_idempotency_key(
                    session,
                    goal_id=goal_id,
                    idempotency_key=idempotency_key,
                ):
                    await session.commit()
                    return
                if goal.version != expected_version:
                    raise GoalVersionConflictError(goal_id, expected_version, goal.version)

                event_sequence = await GoalService._append_event(
                    session,
                    event_type="drift_flagged",
                    goal_id=goal_id,
                    conversation_id=goal.conversation_id,
                    actor_type="system",
                    actor_id="goal_judge",
                    from_status=goal.status,
                    to_status=goal.status,
                    from_version=goal.version,
                    to_version=goal.version,
                    source_event_id=source_event_id,
                    idempotency_key=idempotency_key,
                    payload={"summary": summary, "findings": finding_payloads},
                    evidence=[],
                    now=now,
                )
                await GoalService._refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal.id,
                    status=goal.status,
                    version=goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
                conversation_id = goal.conversation_id
                goal_version = goal.version
                after_state = await GoalService._capture_transition_state(session, goal_id)
                await session.commit()
        except (GoalNotFoundError, GoalServiceError, GoalVersionConflictError):
            raise
        except SQLAlchemyError:
            logger.error(
                "Failed to record goal drift flag",
                event="goal_drift_flag_record_failed",
                data={"goal_id": goal_id},
                exc_info=True,
            )
            raise

        logger.info(
            "Recorded advisory goal drift flag",
            event="goal_drift_flag_recorded",
            data={
                "goal_id": goal_id,
                "conversation_id": conversation_id,
                "goal_version": goal_version,
                "event_sequence": event_sequence,
            },
        )
        # A drift flag changes no durable goal field, so the state rendering is
        # identical either side of it. The findings are the whole point of the
        # event, so it renders unconditionally.
        await GoalService._write_goal_transition_event(
            event_type="drift_flagged",
            after=after_state,
            event_sequence=event_sequence,
            detail_lines=[summary, *_drift_finding_lines(findings)],
            force=True,
        )
        await notify_conversation_stream_changed(conversation_id)

    @staticmethod
    async def record_checkpoint(
        goal_id: str,
        payload: GoalCheckpoint,
        *,
        expected_attention_episode_started_at: datetime | None = None,
    ) -> GoalSnapshot:
        if payload.actor_type != "user":
            reject_reserved_goal_autonomy_metadata(payload.metadata)
        is_attention_reminder = payload.actor_type == "system" and payload.actor_id == ATTENTION_REMINDER_ACTOR_ID
        if not is_attention_reminder:
            _reject_attention_reminder_metadata(payload.metadata)
        if is_attention_reminder != (expected_attention_episode_started_at is not None):
            raise GoalServiceError("System reminders require an expected attention episode")
        now = utc_now_naive()
        closed_continuations: list[GoalContinuationData] = []
        db = await get_database()
        try:
            async with db.async_session_factory() as session:
                goal = await GoalService._fetch_goal_for_update(session, goal_id)
                if goal.archived_at is not None:
                    raise GoalServiceError("Archived goals cannot be checkpointed")
                if is_attention_reminder:
                    marker_result = await session.execute(
                        sa.text(
                            """
                            SELECT created_at
                            FROM conversation_markers
                            WHERE id = :marker_id
                              AND conversation_id = :conversation_id
                              AND source_type = :source_type
                              AND source_id = :goal_id
                              AND kind = :kind
                              AND state = 'active'
                            FOR UPDATE
                            """
                        ),
                        {
                            "marker_id": goal_attention_marker_id(goal_id),
                            "conversation_id": goal.conversation_id,
                            "source_type": GOAL_MARKER_SOURCE_TYPE,
                            "goal_id": goal_id,
                            "kind": payload.attention_marker_kind,
                        },
                    )
                    current_episode_started_at = marker_result.scalar_one_or_none()
                    if current_episode_started_at != expected_attention_episode_started_at:
                        raise GoalAttentionEpisodeConflictError(
                            f"Goal {goal_id} attention episode changed before its reminder"
                        )
                if payload.idempotency_key is not None and await GoalService._has_event_idempotency_key(
                    session,
                    goal_id=goal_id,
                    idempotency_key=payload.idempotency_key,
                ):
                    snapshot = await GoalService._fetch_snapshot(session, goal_id)
                    await session.commit()
                    if snapshot.goal.status == "completed":
                        await GoalService._add_goal_completed_system_event_best_effort(snapshot.goal)
                    return snapshot

                if goal.version != payload.expected_version:
                    raise GoalVersionConflictError(goal_id, payload.expected_version, goal.version)

                criteria = await GoalService._fetch_criteria_for_update(session, goal_id)
                criteria_by_id = {criterion.id: criterion for criterion in criteria}
                for criterion_update in payload.criterion_updates:
                    if criterion_update.criterion_id not in criteria_by_id:
                        raise GoalServiceError(
                            f"Criterion {criterion_update.criterion_id} does not belong to goal {goal_id}"
                        )

                next_status = goal_status_for_checkpoint(payload)
                validate_goal_transition(goal.status, next_status)
                validate_completed_checkpoint(criteria, payload)

                updated_criteria = await GoalService._apply_criterion_updates(
                    session,
                    criteria=criteria,
                    updates=payload.criterion_updates,
                    now=now,
                )
                if updated_criteria:
                    criteria_by_id.update({criterion.id: criterion for criterion in updated_criteria})
                    criteria = [criteria_by_id[criterion.id] for criterion in criteria]

                next_version = goal.version + 1
                event_payload: dict[str, Any] = {"outcome": payload.outcome}
                if payload.summary is not None:
                    event_payload["summary"] = payload.summary
                if payload.status_message is not None:
                    event_payload["status_message"] = payload.status_message
                if payload.expected_fire_at is not None:
                    event_payload["expected_fire_at"] = payload.expected_fire_at.isoformat()
                criterion_update_payload = _criterion_update_payload(payload.criterion_updates)
                if criterion_update_payload:
                    event_payload["criterion_updates"] = criterion_update_payload
                if payload.attention_marker_kind is not None:
                    event_payload["attention_marker_kind"] = payload.attention_marker_kind
                if payload.metadata:
                    event_payload["metadata"] = payload.metadata
                user_attention_marker_kind = goal_user_attention_marker_kind(payload)
                goal_update_metadata = payload.metadata
                if is_attention_reminder and "waiting_on_artifact" in goal.extra_metadata:
                    goal_update_metadata = {
                        **payload.metadata,
                        "waiting_on_artifact": goal.extra_metadata["waiting_on_artifact"],
                    }
                updated_goal = await GoalService._update_goal_run(
                    session,
                    goal=goal,
                    status=next_status,
                    version=next_version,
                    summary=payload.summary,
                    status_message=payload.status_message,
                    metadata=goal_update_metadata,
                    now=now,
                )
                event_sequence = await GoalService._append_event(
                    session,
                    event_type="checkpointed",
                    goal_id=goal_id,
                    conversation_id=goal.conversation_id,
                    actor_type=payload.actor_type,
                    actor_id=payload.actor_id,
                    from_status=goal.status,
                    to_status=next_status,
                    from_version=goal.version,
                    to_version=next_version,
                    source_event_id=payload.source_event_id,
                    idempotency_key=payload.idempotency_key,
                    payload=event_payload,
                    evidence=payload.evidence,
                    now=now,
                )
                await GoalService._refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal_id,
                    status=updated_goal.status,
                    version=updated_goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
                if updated_goal.status not in GOAL_ACTIVE_STATUSES:
                    closed_continuations = (
                        await GoalService._close_open_continuations(
                            session, goal_id=goal_id, status="cancelled", now=now
                        )
                        or []
                    )
                await GoalService._project_goal_attention_marker(
                    session,
                    goal=updated_goal,
                    marker_kind=user_attention_marker_kind,
                    now=now,
                )
                snapshot = await GoalService._fetch_snapshot(session, goal_id)
                after_state = await GoalService._capture_transition_state(session, goal_id, snapshot=snapshot)
                await session.commit()
                _log_goal_state_change(
                    "Checkpointed conversation goal",
                    event="goal_checkpointed",
                    goal_id=goal_id,
                    conversation_id=goal.conversation_id,
                    status=snapshot.goal.status,
                    version=snapshot.goal.version,
                    event_sequence=event_sequence,
                    data={
                        "outcome": payload.outcome,
                        "from_status": goal.status,
                        "to_status": next_status,
                        "actor_type": payload.actor_type,
                        "actor_id": payload.actor_id,
                        "evidence_count": len(payload.evidence),
                        "criteria_update_count": len(payload.criterion_updates),
                    },
                )
                await GoalService._write_goal_transition_event(
                    event_type="checkpointed",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                if snapshot.goal.status == "completed":
                    await GoalService._add_goal_completed_system_event_best_effort(snapshot.goal)
                await notify_conversation_stream_changed(goal.conversation_id)
                await GoalService._cancel_transports_for_closed_continuations(
                    closed_continuations,
                    reason=f"AgentFlow goal checkpointed {snapshot.goal.status}.",
                )
                return snapshot
        except (GoalNotFoundError, GoalServiceError, GoalVersionConflictError):
            raise
        except SQLAlchemyError as exc:
            logger.error(f"Failed to checkpoint goal {goal_id}: {exc}", exc_info=True)
            raise

    @staticmethod
    async def _fetch_active_continuations(session: Any, goal_id: str) -> tuple[GoalContinuationData, ...]:
        result = await session.execute(
            sa.text(
                f"""
                SELECT *
                FROM goal_continuations
                WHERE goal_id = :goal_id
                  AND status IN {_ACTIVE_CONTINUATION_STATUS_SQL}
                ORDER BY created_at ASC, id ASC
                """
            ),
            {"goal_id": goal_id},
        )
        return tuple(GoalService._continuation_from_row(row) for row in result.mappings().all())

    @staticmethod
    async def _fetch_active_attention_marker_kind(session: Any, goal: GoalRunData) -> str | None:
        result = await session.execute(
            sa.text(
                """
                SELECT kind
                FROM conversation_markers
                WHERE id = :marker_id
                  AND conversation_id = :conversation_id
                  AND source_type = :source_type
                  AND source_id = :goal_id
                  AND state = 'active'
                """
            ),
            {
                "marker_id": goal_attention_marker_id(goal.id),
                "conversation_id": goal.conversation_id,
                "source_type": GOAL_MARKER_SOURCE_TYPE,
                "goal_id": goal.id,
            },
        )
        kind = result.scalar_one_or_none()
        return kind if isinstance(kind, str) and kind else None

    @staticmethod
    async def _capture_transition_state(
        session: Any,
        goal_id: str,
        *,
        snapshot: GoalSnapshot | None = None,
    ) -> GoalTransitionState | None:
        """Read everything a transition event renders, inside the mutation's own transaction.

        Called once, after the mutation. Whether the result is worth persisting
        is decided against the digest on the newest persisted transition event,
        not against a second capture taken before the mutation. ``None`` means
        the goal did not exist yet, which only happens on creation.

        Every caller runs this after ``_project_goal_attention_marker`` has
        already written the marker for the new state, so the marker read here
        is the goal's real current attention, not a re-derivation.
        """
        resolved = snapshot if snapshot is not None else await GoalService._fetch_optional_snapshot(session, goal_id)
        if resolved is None:
            return None
        return GoalTransitionState(
            snapshot=resolved,
            continuations=await GoalService._fetch_active_continuations(session, goal_id),
            attention_kind=await GoalService._fetch_active_attention_marker_kind(session, resolved.goal),
        )

    @staticmethod
    async def reconcile_goal_state_event(
        snapshot: GoalSnapshot,
        *,
        reanchor_at_message_count: int | None = None,
    ) -> None:
        """Make the conversation's newest goal event describe the current state.

        Two jobs, one comparison.

        **Reconcile.** Writing a transition event is best-effort after the goal
        transaction commits, so it can fail -- and the part id it would have
        used is derived from that event's sequence, so no later transition ever
        rewrites it. Before this, a lost write meant the model never learned
        about that state change at all. Reading the goal at turn prep and
        comparing the current rendering against the digest on the newest
        persisted event catches exactly that, and costs one indexed read on a
        turn that is already loading the goal.

        **Re-anchor.** ``reanchor_at_message_count`` additionally forces a write
        when the goal has been quiet: a long conversation pushes the newest
        transition event far back in the window, and the re-anchor repeats the
        current state at the tail. It is persisted rather than injected as a
        live-turn reminder, because a reminder is not written into the turn's
        replay input -- the next rebuild of that same turn would drop it, so the
        live request and its replay would render different bytes and break the
        prompt-cache prefix on the very next request.
        """
        db = await get_database()
        async with db.async_session_factory() as session:
            state = await GoalService._capture_transition_state(session, snapshot.goal.id, snapshot=snapshot)
        if state is None:
            return
        if reanchor_at_message_count is not None:
            await GoalService._write_goal_transition_event(
                event_type="checkpointed",
                after=state,
                event_sequence=None,
                part_id=_goal_state_reanchor_part_id(snapshot.goal.id, reanchor_at_message_count),
                force=True,
                trigger_display="Goal status",
            )
            return
        latest = await GoalService.list_recent_events(snapshot.goal.id, limit=1)
        if not latest:
            return
        await GoalService._write_goal_transition_event(
            event_type=latest[0].event_type,
            after=state,
            event_sequence=latest[0].sequence,
        )

    @staticmethod
    async def _last_persisted_transition_state_digest(goal: GoalRunData) -> str | None:
        """Digest of the goal state the newest persisted transition event carries.

        This -- not a snapshot taken before the mutation -- is what the
        edge-trigger compares against. A pre-mutation snapshot answers "did the
        goal change", which is the wrong question: it says nothing about whether
        the event describing the *previous* change ever reached history. Writing
        the event is best-effort after the goal transaction commits, so it can
        fail, and with a before/after comparison that state was then invisible
        to the model forever. Comparing against what is actually in the
        conversation makes the next transition carry the missed state, and makes
        a read-path reconcile the same one-line comparison.
        """
        part = await ConversationService.get_latest_conversation_part_by_id_prefix(
            goal.conversation_id,
            _goal_transition_part_id_prefix(goal.id),
        )
        if part is None or not isinstance(part.extra_metadata, dict):
            return None
        digest = part.extra_metadata.get(_GOAL_STATE_DIGEST_METADATA_KEY)
        return digest if isinstance(digest, str) and digest else None

    @staticmethod
    async def _write_goal_transition_event(
        *,
        event_type: GoalEventType,
        after: GoalTransitionState | None,
        event_sequence: int | None,
        part_id: str | None = None,
        detail_lines: Sequence[str] = (),
        force: bool = False,
        trigger_display: str | None = None,
    ) -> None:
        """Persist one goal state transition into conversation history.

        This is the only way durable goal state reaches the model. The previous
        design rebuilt the whole state as an ``<active_goal_context>`` block on
        every request and placed it ahead of the history, which changed the
        cached prefix every turn; a persisted event never changes after it is
        written.

        Best effort, exactly like the completion card: the goal transaction has
        already committed, so a history-rendering failure must not fail the
        caller or leave durable goal state rolled back. A failure here is
        self-healing: the digest it would have written is not there, so the next
        transition (or the next goal-mode turn's reconcile) sees a difference
        and writes the current state.
        """
        if after is None or (event_sequence is None and part_id is None):
            return
        goal = after.snapshot.goal
        resolved_part_id = part_id if part_id is not None else _goal_transition_part_id(goal.id, event_sequence)
        try:
            previous_state_digest = await GoalService._last_persisted_transition_state_digest(goal)
            rendered = render_goal_transition(
                event_type=event_type,
                previous_state_digest=previous_state_digest,
                after=after,
                detail_lines=detail_lines,
                force=force,
                trigger_display=trigger_display,
            )
            if rendered is None:
                return
            await write_system_event(
                conversation_id=goal.conversation_id,
                part_id=resolved_part_id,
                kind=SystemEventKind.GOAL_TRANSITION,
                trigger_display=rendered.trigger_display,
                body=rendered.body,
                attrs={"goal_id": goal.id, "transition": event_type},
                metadata={
                    "goal_id": goal.id,
                    "goal_status": goal.status,
                    "goal_version": goal.version,
                    "goal_event_type": event_type,
                    "goal_event_sequence": event_sequence,
                    _GOAL_STATE_DIGEST_METADATA_KEY: rendered.state_digest,
                },
            )
        except Exception as exc:  # noqa: BLE001 - goal state is committed; history rendering is compensating
            logger.error(
                f"Failed to persist goal transition event for goal {goal.id}: {exc}",
                exc_info=True,
                event="goal_transition_event_failed",
                data={
                    "goal_id": goal.id,
                    "conversation_id": goal.conversation_id,
                    "goal_event_type": event_type,
                    "goal_event_sequence": event_sequence,
                },
            )

    @staticmethod
    async def _add_goal_completed_system_event(goal: GoalRunData) -> None:
        completed_at = goal.completed_at or goal.updated_at
        duration_seconds = _goal_duration_seconds(goal.created_at, completed_at)
        duration_label = _goal_duration_label(duration_seconds)
        trigger_display = f"Goal completed in {duration_label}"
        body_lines = [
            trigger_display,
            "",
            f"Objective: {goal.objective}",
        ]
        if goal.current_summary:
            body_lines.extend(["", f"Summary: {goal.current_summary}"])

        await write_system_event(
            conversation_id=goal.conversation_id,
            part_id=_goal_completed_part_id(goal.id),
            kind=SystemEventKind.GOAL_COMPLETED,
            trigger_display=trigger_display,
            body="\n".join(body_lines),
            attrs={
                "goal_id": goal.id,
                "duration_seconds": duration_seconds,
            },
            metadata={
                "goal_id": goal.id,
                "duration_seconds": duration_seconds,
            },
            internal_action=OpenConversationGoalSystemEventAction(
                label="Open goal",
                conversation_id=goal.conversation_id,
            ),
        )

    @staticmethod
    async def _add_goal_completed_system_event_best_effort(goal: GoalRunData) -> None:
        try:
            await GoalService._add_goal_completed_system_event(goal)
        except Exception as exc:  # noqa: BLE001 - completion already committed; do not fail checkpoint
            logger.error(
                f"Failed to persist goal completion event for goal {goal.id}: {exc}",
                exc_info=True,
                event="goal_completion_event_failed",
                data={"goal_id": goal.id, "conversation_id": goal.conversation_id},
            )

    @staticmethod
    async def list_events(goal_id: str, *, after_sequence: int | None = None, limit: int = 100) -> list[GoalEventData]:
        if limit <= 0 or limit > 500:
            raise ValueError("limit must be between 1 and 500")
        if after_sequence is not None and after_sequence < 0:
            raise ValueError("after_sequence must be non-negative")
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    """
                    SELECT *
                    FROM goal_events
                    WHERE goal_id = :goal_id
                      AND (:after_sequence IS NULL OR sequence > :after_sequence)
                    ORDER BY sequence ASC
                    LIMIT :limit
                    """
                ),
                {"goal_id": goal_id, "after_sequence": after_sequence, "limit": limit},
            )
            return [GoalService._event_from_row(row) for row in result.mappings().all()]

    @staticmethod
    async def list_recent_events(
        goal_id: str,
        *,
        before_sequence: int | None = None,
        limit: int = 20,
    ) -> list[GoalEventData]:
        if limit <= 0 or limit > 500:
            raise ValueError("limit must be between 1 and 500")
        if before_sequence is not None and before_sequence <= 0:
            raise ValueError("before_sequence must be positive")
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    """
                    SELECT *
                    FROM goal_events
                    WHERE goal_id = :goal_id
                      AND (:before_sequence IS NULL OR sequence < :before_sequence)
                    ORDER BY sequence DESC
                    LIMIT :limit
                    """
                ).bindparams(sa.bindparam("before_sequence", type_=sa.BigInteger())),
                {
                    "goal_id": goal_id,
                    "before_sequence": before_sequence,
                    "limit": limit,
                },
            )
            events = [GoalService._event_from_row(row) for row in result.mappings().all()]
            return list(reversed(events))

    @staticmethod
    async def get_next_status_event(
        goal_id: str,
        *,
        after_sequence: int,
    ) -> GoalEventData | None:
        if after_sequence <= 0:
            raise ValueError("after_sequence must be positive")
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    """
                    SELECT *
                    FROM goal_events
                    WHERE goal_id = :goal_id
                      AND sequence > :after_sequence
                      AND to_status IS NOT NULL
                    ORDER BY sequence ASC
                    LIMIT 1
                    """
                ),
                {"goal_id": goal_id, "after_sequence": after_sequence},
            )
            row = result.mappings().one_or_none()
            return GoalService._event_from_row(row) if row is not None else None

    @staticmethod
    async def list_events_after_version(goal_id: str, *, after_version: int) -> list[GoalEventData]:
        if after_version < 0:
            raise ValueError("after_version must be non-negative")
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    """
                    SELECT *
                    FROM goal_events
                    WHERE goal_id = :goal_id
                      AND to_version IS NOT NULL
                      AND to_version > :after_version
                    ORDER BY sequence ASC
                    """
                ),
                {"goal_id": goal_id, "after_version": after_version},
            )
            return [GoalService._event_from_row(row) for row in result.mappings().all()]

    @staticmethod
    async def has_event_idempotency_key(goal_id: str, idempotency_key: str) -> bool:
        db = await get_database()
        async with db.async_session_factory() as session:
            return await GoalService._has_event_idempotency_key(
                session,
                goal_id=goal_id,
                idempotency_key=idempotency_key,
            )

    @staticmethod
    async def _insert_criteria(
        session: Any,
        *,
        goal_id: str,
        criteria: Sequence[GoalCriterionDraft],
        start_ordinal: int,
        now: Any,
    ) -> list[GoalCriterionData]:
        if not criteria:
            return []

        input_rows = [
            {
                "input_ordinal": input_ordinal,
                "id": _new_id(_CRITERION_ID_PREFIX),
                "title": criterion.title,
                "ordinal": start_ordinal + input_ordinal,
                "extra_metadata": criterion.metadata,
            }
            for input_ordinal, criterion in enumerate(criteria)
        ]
        result = await session.execute(
            sa.text(
                """
                WITH input_rows AS (
                    SELECT *
                    FROM jsonb_to_recordset(CAST(:criteria AS jsonb)) AS input_row(
                        input_ordinal integer,
                        id text,
                        title text,
                        ordinal integer,
                        extra_metadata jsonb
                    )
                ),
                inserted AS (
                    INSERT INTO goal_criteria (
                        id,
                        goal_id,
                        title,
                        status,
                        ordinal,
                        evidence,
                        extra_metadata,
                        created_at,
                        updated_at
                    )
                    SELECT
                        input_rows.id,
                        :goal_id,
                        input_rows.title,
                        'pending',
                        input_rows.ordinal,
                        '[]'::jsonb,
                        input_rows.extra_metadata,
                        :created_at,
                        :updated_at
                    FROM input_rows
                    ORDER BY input_rows.input_ordinal
                    RETURNING *
                )
                SELECT inserted.*
                FROM inserted
                JOIN input_rows ON input_rows.id = inserted.id
                ORDER BY input_rows.input_ordinal
                """
            ),
            {
                "goal_id": goal_id,
                "criteria": _json_dumps(input_rows),
                "created_at": now,
                "updated_at": now,
            },
        )
        return [GoalService._criterion_from_row(row) for row in result.mappings().all()]

    @staticmethod
    async def _fetch_goal_for_update(session: Any, goal_id: str) -> GoalRunData:
        result = await session.execute(
            sa.text(
                """
                SELECT *
                FROM goal_runs
                WHERE id = :goal_id
                FOR UPDATE
                """
            ),
            {"goal_id": goal_id},
        )
        row = result.mappings().one_or_none()
        if row is None:
            raise GoalNotFoundError(f"Goal {goal_id} not found")
        return GoalService._goal_from_row(row)

    @staticmethod
    async def _fetch_current_open_goal_for_update(session: Any, conversation_id: str) -> GoalRunData:
        result = await session.execute(
            sa.text(
                f"""
                SELECT *
                FROM goal_runs
                WHERE conversation_id = :conversation_id
                  AND {_OPEN_GOAL_WHERE_SQL}
                ORDER BY updated_at DESC, created_at DESC
                LIMIT 1
                FOR UPDATE
                """
            ),
            {"conversation_id": conversation_id},
        )
        row = result.mappings().one_or_none()
        if row is None:
            raise GoalNotFoundError(f"Conversation {conversation_id} has no open goal")
        return GoalService._goal_from_row(row)

    @staticmethod
    async def _fetch_latest_unarchived_goal_for_update(session: Any, conversation_id: str) -> GoalRunData:
        result = await session.execute(
            sa.text(
                """
                SELECT *
                FROM goal_runs
                WHERE conversation_id = :conversation_id
                  AND archived_at IS NULL
                ORDER BY updated_at DESC, created_at DESC
                LIMIT 1
                FOR UPDATE
                """
            ),
            {"conversation_id": conversation_id},
        )
        row = result.mappings().one_or_none()
        if row is None:
            raise GoalNotFoundError(f"Conversation {conversation_id} has no visible goal")
        return GoalService._goal_from_row(row)

    @staticmethod
    async def _fetch_continuation_for_update(session: Any, continuation_id: str) -> GoalContinuationData:
        result = await session.execute(
            sa.text(
                """
                SELECT *
                FROM goal_continuations
                WHERE id = :continuation_id
                FOR UPDATE
                """
            ),
            {"continuation_id": continuation_id},
        )
        row = result.mappings().one_or_none()
        if row is None:
            raise GoalNotFoundError(f"Continuation {continuation_id} not found")
        return GoalService._continuation_from_row(row)

    @staticmethod
    async def _fetch_continuation_by_idempotency_key(
        session: Any,
        *,
        goal_id: str,
        idempotency_key: str,
    ) -> GoalContinuationData | None:
        result = await session.execute(
            sa.text(
                """
                SELECT *
                FROM goal_continuations
                WHERE goal_id = :goal_id
                  AND idempotency_key = :idempotency_key
                LIMIT 1
                """
            ),
            {"goal_id": goal_id, "idempotency_key": idempotency_key},
        )
        row = result.mappings().one_or_none()
        if row is None:
            return None
        return GoalService._continuation_from_row(row)

    async def _mark_continuation_completed(
        session: Any, *, continuation_id: str, now: Any
    ) -> GoalContinuationData | None:
        result = await session.execute(
            sa.text(
                f"""
                UPDATE goal_continuations
                SET status = 'completed',
                    updated_at = :updated_at,
                    completed_at = COALESCE(completed_at, :updated_at)
                WHERE id = :continuation_id
                  AND status IN {_ACTIVE_CONTINUATION_STATUS_SQL}
                RETURNING *
                """
            ),
            {"continuation_id": continuation_id, "updated_at": now},
        )
        row = result.mappings().one_or_none()
        return GoalService._continuation_from_row(row) if row is not None else None

    @staticmethod
    async def _append_continuation_closed_event(
        session: Any,
        *,
        goal: GoalRunData,
        continuation: GoalContinuationData,
        previous_status: GoalContinuationStatus,
        actor_type: GoalActorType,
        actor_id: str,
        now: Any,
    ) -> int:
        return await GoalService._append_event(
            session,
            event_type="continuation_closed",
            goal_id=continuation.goal_id,
            conversation_id=continuation.conversation_id,
            actor_type=actor_type,
            actor_id=actor_id,
            from_status=None,
            to_status=None,
            from_version=goal.version,
            to_version=goal.version,
            source_event_id=continuation.workflow_run_id,
            idempotency_key=None,
            payload={
                "continuation_id": continuation.id,
                "previous_status": previous_status,
                "status": continuation.status,
            },
            evidence=[],
            now=now,
        )

    @staticmethod
    async def _close_continuation(
        session: Any,
        *,
        continuation_id: str,
        status: GoalContinuationStatus,
        now: Any,
    ) -> GoalContinuationData | None:
        result = await session.execute(
            sa.text(
                f"""
                UPDATE goal_continuations
                SET status = :status,
                    updated_at = :updated_at,
                    cancelled_at = CASE
                        WHEN :mark_cancelled THEN COALESCE(cancelled_at, :updated_at)
                        ELSE cancelled_at
                    END,
                    failed_at = CASE
                        WHEN :mark_failed THEN COALESCE(failed_at, :updated_at)
                        ELSE failed_at
                    END
                WHERE id = :continuation_id
                  AND status IN {_ACTIVE_CONTINUATION_STATUS_SQL}
                RETURNING *
                """
            ),
            {
                "continuation_id": continuation_id,
                "status": status,
                "updated_at": now,
                "mark_cancelled": status == "cancelled",
                "mark_failed": status == "failed",
            },
        )
        row = result.mappings().one_or_none()
        return GoalService._continuation_from_row(row) if row is not None else None

    @staticmethod
    async def _close_open_continuations(
        session: Any, *, goal_id: str, status: str, now: Any
    ) -> list[GoalContinuationData]:
        result = await session.execute(
            sa.text(
                f"""
                UPDATE goal_continuations
                SET status = :status,
                    updated_at = :updated_at,
                    cancelled_at = CASE
                        WHEN :mark_cancelled THEN COALESCE(cancelled_at, :updated_at)
                        ELSE cancelled_at
                    END,
                    failed_at = CASE
                        WHEN :mark_failed THEN COALESCE(failed_at, :updated_at)
                        ELSE failed_at
                    END
                WHERE goal_id = :goal_id
                  AND status IN {_ACTIVE_CONTINUATION_STATUS_SQL}
                RETURNING *
                """
            ),
            {
                "goal_id": goal_id,
                "status": status,
                "updated_at": now,
                "mark_cancelled": status == "cancelled",
                "mark_failed": status == "failed",
            },
        )
        return [GoalService._continuation_from_row(row) for row in result.mappings().all()]

    @staticmethod
    async def _cancel_transports_for_closed_continuations(
        continuations: Sequence[GoalContinuationData],
        *,
        reason: str,
        winning_timer_job_id: str | None = None,
    ) -> None:
        if not continuations:
            return
        from framework.batch.job_store import mark_cancelled
        from framework.services.goal_timer_jobs import goal_timer_job_id, timed_branch_ids
        from framework.services.goal_workflow_cancellation import cancel_goal_external_wait_best_effort

        seen_workflow_runs: set[str] = set()
        seen_timer_jobs: set[str] = set()
        for continuation in continuations:
            for branch_id in timed_branch_ids(continuation):
                timer_job_id = goal_timer_job_id(continuation.id, branch_id)
                if timer_job_id == winning_timer_job_id or timer_job_id in seen_timer_jobs:
                    continue
                seen_timer_jobs.add(timer_job_id)
                try:
                    await mark_cancelled(timer_job_id, reason)
                except Exception as exc:  # noqa: BLE001 - goal state is committed; timer cleanup is compensating.
                    logger.warning(
                        "Failed to cancel timer job for closed goal wait",
                        event="goal_timer_cancellation_failed",
                        data={
                            "continuation_id": continuation.id,
                            "job_id": timer_job_id,
                            "error_type": type(exc).__name__,
                        },
                        exc_info=True,
                    )
            workflow_run_id = continuation.workflow_run_id
            if workflow_run_id is None or workflow_run_id in seen_workflow_runs:
                continue
            seen_workflow_runs.add(workflow_run_id)
            await cancel_goal_external_wait_best_effort(workflow_run_id=workflow_run_id, reason=reason)

    @staticmethod
    async def _fetch_criteria_for_update(session: Any, goal_id: str) -> list[GoalCriterionData]:
        result = await session.execute(
            sa.text(
                """
                SELECT *
                FROM goal_criteria
                WHERE goal_id = :goal_id
                ORDER BY ordinal ASC
                FOR UPDATE
                """
            ),
            {"goal_id": goal_id},
        )
        return [GoalService._criterion_from_row(row) for row in result.mappings().all()]

    @staticmethod
    async def _apply_criterion_updates(
        session: Any,
        *,
        criteria: Sequence[GoalCriterionData],
        updates: Sequence[GoalCriterionUpdate],
        now: Any,
    ) -> list[GoalCriterionData]:
        if not updates:
            return []

        criteria_by_id = {criterion.id: criterion for criterion in criteria}
        final_rows_by_id: dict[str, dict[str, Any]] = {}
        for input_ordinal, update in enumerate(updates):
            current = criteria_by_id[update.criterion_id]
            previous = final_rows_by_id.get(current.id)
            final_rows_by_id[current.id] = {
                "input_ordinal": input_ordinal,
                "criterion_id": current.id,
                "status": update.status
                if update.status is not None
                else (previous or {}).get("status", current.status),
                "note": update.note if update.note is not None else (previous or {}).get("note", current.note),
                "evidence": _evidence_payload([*current.evidence, *update.evidence]),
                "extra_metadata": merge_json_objects(current.extra_metadata, update.metadata),
            }

        result = await session.execute(
            sa.text(
                """
                WITH input_rows AS (
                    SELECT *
                    FROM jsonb_to_recordset(CAST(:criterion_updates AS jsonb)) AS input_row(
                        input_ordinal integer,
                        criterion_id text,
                        status text,
                        note text,
                        evidence jsonb,
                        extra_metadata jsonb
                    )
                ),
                updated AS (
                    UPDATE goal_criteria AS criterion
                    SET status = input_rows.status,
                        note = input_rows.note,
                        evidence = input_rows.evidence,
                        extra_metadata = input_rows.extra_metadata,
                        updated_at = :updated_at
                    FROM input_rows
                    WHERE criterion.id = input_rows.criterion_id
                      AND criterion.goal_id = :goal_id
                    RETURNING criterion.*
                )
                SELECT updated.*
                FROM updated
                JOIN input_rows ON input_rows.criterion_id = updated.id
                ORDER BY input_rows.input_ordinal
                """
            ),
            {
                "criterion_updates": _json_dumps(list(final_rows_by_id.values())),
                "updated_at": now,
                "goal_id": criteria[0].goal_id,
            },
        )
        updated_by_id = {
            criterion.id: criterion
            for criterion in (GoalService._criterion_from_row(row) for row in result.mappings().all())
        }
        if len(updated_by_id) != len(final_rows_by_id):
            raise GoalServiceError("One or more goal criteria disappeared while applying locked updates")
        return [updated_by_id[update.criterion_id] for update in updates]

    @staticmethod
    async def _update_goal_run(
        session: Any,
        *,
        goal: GoalRunData,
        status: GoalRunStatus,
        version: int,
        summary: str | None,
        status_message: str | None,
        metadata: dict[str, Any],
        now: Any,
    ) -> GoalRunData:
        if GOAL_JOURNAL_METADATA_KEY in metadata:
            raise GoalServiceError(f"checkpoint metadata cannot include reserved key {GOAL_JOURNAL_METADATA_KEY!r}")
        extra_metadata = merge_json_objects(goal.extra_metadata, metadata)
        if "waiting_on_artifact" in metadata:
            waiting_on_artifact = metadata.get("waiting_on_artifact")
            if isinstance(waiting_on_artifact, dict):
                extra_metadata["waiting_on_artifact"] = {
                    **waiting_on_artifact,
                    "goal_version": version,
                }
        else:
            extra_metadata.pop("waiting_on_artifact", None)
        completed_at = now if status == "completed" else goal.completed_at
        cancelled_at = now if status == "cancelled" else goal.cancelled_at
        result = await session.execute(
            sa.text(
                """
                UPDATE goal_runs
                SET status = :status,
                    version = :version,
                    current_summary = COALESCE(:current_summary, current_summary),
                    current_status_message = :current_status_message,
                    extra_metadata = CAST(:extra_metadata AS jsonb),
                    updated_at = :updated_at,
                    completed_at = :completed_at,
                    cancelled_at = :cancelled_at
                WHERE id = :goal_id
                RETURNING *
                """
            ),
            {
                "goal_id": goal.id,
                "status": status,
                "version": version,
                "current_summary": summary,
                "current_status_message": status_message,
                "extra_metadata": _json_dumps(extra_metadata),
                "updated_at": now,
                "completed_at": completed_at,
                "cancelled_at": cancelled_at,
            },
        )
        row = result.mappings().one()
        return GoalService._goal_from_row(row)

    @staticmethod
    async def _bump_goal_version_for_criteria_update(
        session: Any,
        *,
        goal: GoalRunData,
        version: int,
        summary: str,
        now: Any,
    ) -> GoalRunData:
        result = await session.execute(
            sa.text(
                """
                UPDATE goal_runs
                SET version = :version,
                    current_summary = :current_summary,
                    updated_at = :updated_at
                WHERE id = :goal_id
                RETURNING *
                """
            ),
            {
                "goal_id": goal.id,
                "version": version,
                "current_summary": summary,
                "updated_at": now,
            },
        )
        return GoalService._goal_from_row(result.mappings().one())

    @staticmethod
    async def _reopen_goal_run(
        session: Any,
        *,
        goal: GoalRunData,
        version: int,
        status_message: str,
        now: Any,
    ) -> GoalRunData:
        result = await session.execute(
            sa.text(
                """
                UPDATE goal_runs
                SET status = 'in_progress',
                    version = :version,
                    current_status_message = :current_status_message,
                    updated_at = :updated_at,
                    completed_at = NULL,
                    cancelled_at = NULL
                WHERE id = :goal_id
                  AND archived_at IS NULL
                RETURNING *
                """
            ),
            {
                "goal_id": goal.id,
                "version": version,
                "current_status_message": status_message,
                "updated_at": now,
            },
        )
        row = result.mappings().one_or_none()
        if row is None:
            raise GoalNotFoundError(f"Goal {goal.id} is already archived")
        return GoalService._goal_from_row(row)

    @staticmethod
    async def _archive_goal_run(
        session: Any,
        *,
        goal: GoalRunData,
        version: int,
        status_message: str,
        now: Any,
    ) -> GoalRunData:
        result = await session.execute(
            sa.text(
                """
                UPDATE goal_runs
                SET version = :version,
                    current_status_message = :current_status_message,
                    updated_at = :updated_at,
                    archived_at = COALESCE(archived_at, :updated_at)
                WHERE id = :goal_id
                  AND archived_at IS NULL
                RETURNING *
                """
            ),
            {
                "goal_id": goal.id,
                "version": version,
                "current_status_message": status_message,
                "updated_at": now,
            },
        )
        row = result.mappings().one_or_none()
        if row is None:
            raise GoalNotFoundError(f"Goal {goal.id} is already archived")
        return GoalService._goal_from_row(row)

    @staticmethod
    async def _append_event(
        session: Any,
        *,
        event_type: GoalEventType,
        goal_id: str,
        conversation_id: str,
        actor_type: str,
        actor_id: str | None,
        from_status: str | None,
        to_status: str | None,
        from_version: int | None,
        to_version: int | None,
        source_event_id: str | None,
        idempotency_key: str | None,
        payload: dict[str, Any],
        evidence: Sequence[GoalEvidence],
        now: Any,
    ) -> int:
        event_id = (
            _event_id_for_idempotency(goal_id, idempotency_key)
            if idempotency_key is not None
            else _new_id(_EVENT_ID_PREFIX)
        )
        append_statement = sa.text(
            """
                INSERT INTO goal_events (
                    id,
                    goal_id,
                    conversation_id,
                    sequence,
                    event_type,
                    actor_type,
                    actor_id,
                    from_status,
                    to_status,
                    from_version,
                    to_version,
                    source_event_id,
                    idempotency_key,
                    payload,
                    evidence,
                    created_at
                )
                VALUES (
                    :id,
                    :goal_id,
                    :conversation_id,
                    (
                        SELECT COALESCE(MAX(existing.sequence), 0) + 1
                        FROM goal_events AS existing
                        WHERE existing.goal_id = :goal_id
                    ),
                    :event_type,
                    :actor_type,
                    :actor_id,
                    :from_status,
                    :to_status,
                    :from_version,
                    :to_version,
                    :source_event_id,
                    :idempotency_key,
                    CAST(:payload AS jsonb),
                    CAST(:evidence AS jsonb),
                    :created_at
                )
                ON CONFLICT DO NOTHING
                RETURNING sequence
                """
        ).bindparams(sa.bindparam("goal_id", type_=sa.String(length=255)))
        result = await session.execute(
            append_statement,
            {
                "id": event_id,
                "goal_id": goal_id,
                "conversation_id": conversation_id,
                "event_type": event_type,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "from_status": from_status,
                "to_status": to_status,
                "from_version": from_version,
                "to_version": to_version,
                "source_event_id": source_event_id,
                "idempotency_key": idempotency_key,
                "payload": _json_dumps(payload),
                "evidence": _json_dumps(_evidence_payload(evidence)),
                "created_at": now,
            },
        )
        sequence = result.scalar_one_or_none()
        if sequence is None:
            raise GoalServiceError(f"Could not append goal event for goal {goal_id}; event conflict")
        return int(sequence)

    @staticmethod
    async def _has_event_idempotency_key(session: Any, *, goal_id: str, idempotency_key: str) -> bool:
        result = await session.execute(
            sa.text(
                """
                SELECT 1
                FROM goal_events
                WHERE goal_id = :goal_id
                  AND idempotency_key = :idempotency_key
                LIMIT 1
                """
            ),
            {"goal_id": goal_id, "idempotency_key": idempotency_key},
        )
        return result.scalar_one_or_none() is not None

    @staticmethod
    async def _fetch_event_by_idempotency_key(
        session: Any,
        *,
        goal_id: str,
        idempotency_key: str,
    ) -> GoalEventData | None:
        result = await session.execute(
            sa.text(
                """
                SELECT *
                FROM goal_events
                WHERE goal_id = :goal_id
                  AND idempotency_key = :idempotency_key
                LIMIT 1
                """
            ),
            {"goal_id": goal_id, "idempotency_key": idempotency_key},
        )
        row = result.mappings().one_or_none()
        if row is None:
            return None
        return GoalService._event_from_row(row)

    @staticmethod
    async def _refresh_conversation_goal_summary(
        session: Any,
        *,
        conversation_id: str,
        goal_id: str,
        status: GoalRunStatus,
        version: int,
        event_sequence: int,
        now: Any,
        remember_as_last: bool = True,
    ) -> None:
        if not remember_as_last:
            statement = sa.text(
                f"""
                UPDATE conversations
                SET extra_metadata = (
                    COALESCE(extra_metadata::jsonb, '{{}}'::jsonb)
                    - '{GOAL_METADATA_ACTIVE_ID_KEY}'
                    - '{GOAL_METADATA_ACTIVE_STATUS_KEY}'
                    - '{GOAL_METADATA_ACTIVE_VERSION_KEY}'
                    - '{GOAL_METADATA_ACTIVE_EVENT_SEQUENCE_KEY}'
                    - '{GOAL_METADATA_LAST_ID_KEY}'
                    - '{GOAL_METADATA_LAST_STATUS_KEY}'
                    - '{GOAL_METADATA_LAST_VERSION_KEY}'
                    - '{GOAL_METADATA_LAST_EVENT_SEQUENCE_KEY}'
                ),
                updated_at = :updated_at
                WHERE id = :conversation_id
                """
            )
        elif status in GOAL_OPEN_STATUSES:
            statement = sa.text(
                f"""
                UPDATE conversations
                SET extra_metadata = (
                    COALESCE(extra_metadata::jsonb, '{{}}'::jsonb)
                    || jsonb_build_object(
                        '{GOAL_METADATA_ACTIVE_ID_KEY}', CAST(:goal_id AS text),
                        '{GOAL_METADATA_ACTIVE_STATUS_KEY}', CAST(:status AS text),
                        '{GOAL_METADATA_ACTIVE_VERSION_KEY}', CAST(:version AS bigint),
                        '{GOAL_METADATA_ACTIVE_EVENT_SEQUENCE_KEY}', CAST(:event_sequence AS bigint)
                    )
                ),
                updated_at = :updated_at
                WHERE id = :conversation_id
                """
            )
        else:
            statement = sa.text(
                f"""
                UPDATE conversations
                SET extra_metadata = (
                    CASE
                        WHEN COALESCE(extra_metadata::jsonb, '{{}}'::jsonb)->>'{GOAL_METADATA_ACTIVE_ID_KEY}'
                            = CAST(:goal_id AS text)
                        THEN COALESCE(extra_metadata::jsonb, '{{}}'::jsonb)
                            - '{GOAL_METADATA_ACTIVE_ID_KEY}'
                            - '{GOAL_METADATA_ACTIVE_STATUS_KEY}'
                            - '{GOAL_METADATA_ACTIVE_VERSION_KEY}'
                            - '{GOAL_METADATA_ACTIVE_EVENT_SEQUENCE_KEY}'
                        ELSE COALESCE(extra_metadata::jsonb, '{{}}'::jsonb)
                    END
                    || jsonb_build_object(
                        '{GOAL_METADATA_LAST_ID_KEY}', CAST(:goal_id AS text),
                        '{GOAL_METADATA_LAST_STATUS_KEY}', CAST(:status AS text),
                        '{GOAL_METADATA_LAST_VERSION_KEY}', CAST(:version AS bigint),
                        '{GOAL_METADATA_LAST_EVENT_SEQUENCE_KEY}', CAST(:event_sequence AS bigint)
                    )
                ),
                updated_at = :updated_at
                WHERE id = :conversation_id
                """
            )
        result = await session.execute(
            statement,
            {
                "conversation_id": conversation_id,
                "goal_id": goal_id,
                "status": status,
                "version": version,
                "event_sequence": event_sequence,
                "updated_at": now,
            },
        )
        if getattr(result, "rowcount", None) == 0:
            raise GoalServiceError(f"Conversation {conversation_id} not found while refreshing goal summary {goal_id}")

    @staticmethod
    async def _project_goal_attention_marker(
        session: Any,
        *,
        goal: GoalRunData,
        marker_kind: ConversationMarkerKind | None = None,
        now: Any,
        resolve_when_absent: bool = True,
    ) -> None:
        marker_id = goal_attention_marker_id(goal.id)
        projected_kind = goal_attention_marker_kind(goal, marker_kind=marker_kind)
        if projected_kind is None:
            if not resolve_when_absent:
                return
            await session.execute(
                sa.text(
                    """
                    WITH cleared_goal AS (
                        UPDATE goal_runs
                        SET extra_metadata = extra_metadata - CAST(:reminder_metadata_key AS text)
                        WHERE id = :goal_id
                          AND extra_metadata ? CAST(:reminder_metadata_key AS text)
                    )
                    UPDATE conversation_markers
                    SET state = 'resolved',
                        resolved_at = :updated_at,
                        updated_at = :updated_at
                    WHERE id = :marker_id
                      AND conversation_id = :conversation_id
                      AND source_type = :source_type
                      AND source_id = :goal_id
                      AND state = 'active'
                    """
                ),
                {
                    "marker_id": marker_id,
                    "conversation_id": goal.conversation_id,
                    "source_type": GOAL_MARKER_SOURCE_TYPE,
                    "goal_id": goal.id,
                    "reminder_metadata_key": ATTENTION_REMINDERS_METADATA_KEY,
                    "updated_at": now,
                },
            )
            return

        await session.execute(
            sa.text(
                """
                INSERT INTO conversation_markers (
                    id,
                    conversation_id,
                    user_id,
                    kind,
                    state,
                    source_type,
                    source_id,
                    value,
                    created_at,
                    updated_at,
                    resolved_at
                )
                VALUES (
                    :marker_id,
                    :conversation_id,
                    NULL,
                    :kind,
                    'active',
                    :source_type,
                    :goal_id,
                    CAST(:value_json AS jsonb),
                    :updated_at,
                    :updated_at,
                    NULL
                )
                ON CONFLICT (id) DO UPDATE SET
                    user_id = NULL,
                    kind = EXCLUDED.kind,
                    state = 'active',
                    source_type = EXCLUDED.source_type,
                    source_id = EXCLUDED.source_id,
                    value = EXCLUDED.value,
                    created_at = CASE
                        WHEN conversation_markers.state = 'active'
                        THEN conversation_markers.created_at
                        ELSE EXCLUDED.created_at
                    END,
                    updated_at = EXCLUDED.updated_at,
                    resolved_at = NULL
                WHERE conversation_markers.conversation_id = EXCLUDED.conversation_id
                  AND conversation_markers.source_type = EXCLUDED.source_type
                  AND conversation_markers.source_id = EXCLUDED.source_id
                """
            ),
            {
                "marker_id": marker_id,
                "conversation_id": goal.conversation_id,
                "kind": projected_kind,
                "source_type": GOAL_MARKER_SOURCE_TYPE,
                "goal_id": goal.id,
                "value_json": _json_dumps(goal_attention_marker_value(goal)),
                "updated_at": now,
            },
        )

    @staticmethod
    async def _fetch_snapshot(session: Any, goal_id: str) -> GoalSnapshot:
        snapshot = await GoalService._fetch_optional_snapshot(session, goal_id)
        if snapshot is None:
            raise GoalNotFoundError(f"Goal {goal_id} not found")
        return snapshot

    @staticmethod
    async def _fetch_optional_snapshot(session: Any, goal_id: str) -> GoalSnapshot | None:
        goal_result = await session.execute(
            sa.text("SELECT * FROM goal_runs WHERE id = :goal_id"), {"goal_id": goal_id}
        )
        goal_row = goal_result.mappings().one_or_none()
        if goal_row is None:
            return None
        criteria_result = await session.execute(
            sa.text("SELECT * FROM goal_criteria WHERE goal_id = :goal_id ORDER BY ordinal ASC"),
            {"goal_id": goal_id},
        )
        return GoalSnapshot(
            goal=GoalService._goal_from_row(goal_row),
            criteria=[GoalService._criterion_from_row(row) for row in criteria_result.mappings().all()],
        )

    @staticmethod
    def _goal_from_row(row: Mapping[str, Any]) -> GoalRunData:
        return GoalRunData(
            id=str(row["id"]),
            conversation_id=str(row["conversation_id"]),
            objective=str(row["objective"]),
            status=row["status"],
            version=int(row["version"]),
            created_by_user_id=row.get("created_by_user_id"),
            current_summary=row.get("current_summary"),
            current_status_message=row.get("current_status_message"),
            deadline_at=row.get("deadline_at"),
            extra_metadata=_json_object_from_db(row.get("extra_metadata"), "goal_runs.extra_metadata"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row.get("completed_at"),
            cancelled_at=row.get("cancelled_at"),
            archived_at=row.get("archived_at"),
        )

    @staticmethod
    def _criterion_from_row(row: Mapping[str, Any]) -> GoalCriterionData:
        return GoalCriterionData(
            id=str(row["id"]),
            goal_id=str(row["goal_id"]),
            title=str(row["title"]),
            status=row["status"],
            ordinal=int(row["ordinal"]),
            note=row.get("note"),
            evidence=[
                GoalEvidence.model_validate(item)
                for item in _json_list_from_db(row.get("evidence"), "goal_criteria.evidence")
            ],
            extra_metadata=_json_object_from_db(row.get("extra_metadata"), "goal_criteria.extra_metadata"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _event_from_row(row: Mapping[str, Any]) -> GoalEventData:
        return GoalEventData(
            id=str(row["id"]),
            goal_id=str(row["goal_id"]),
            conversation_id=str(row["conversation_id"]),
            sequence=int(row["sequence"]),
            event_type=row["event_type"],
            actor_type=row["actor_type"],
            actor_id=row.get("actor_id"),
            from_status=row.get("from_status"),
            to_status=row.get("to_status"),
            from_version=row.get("from_version"),
            to_version=row.get("to_version"),
            source_event_id=row.get("source_event_id"),
            idempotency_key=row.get("idempotency_key"),
            payload=_json_object_from_db(row.get("payload"), "goal_events.payload"),
            evidence=[
                GoalEvidence.model_validate(item)
                for item in _json_list_from_db(row.get("evidence"), "goal_events.evidence")
            ],
            created_at=row["created_at"],
        )

    @staticmethod
    def _continuation_from_row(row: Mapping[str, Any]) -> GoalContinuationData:
        return GoalContinuationData(
            id=str(row["id"]),
            goal_id=str(row["goal_id"]),
            conversation_id=str(row["conversation_id"]),
            goal_version=int(row["goal_version"]),
            status=row["status"],
            summary=str(row["summary"]),
            workflow_id=row.get("workflow_id"),
            workflow_run_id=row.get("workflow_run_id"),
            wait_kind=row.get("wait_kind"),
            expected_fire_at=row.get("expected_fire_at"),
            health_check_at=row.get("health_check_at"),
            expected_event=_json_object_from_db(row.get("expected_event"), "goal_continuations.expected_event"),
            idempotency_key=row.get("idempotency_key"),
            extra_metadata=_json_object_from_db(row.get("extra_metadata"), "goal_continuations.extra_metadata"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row.get("completed_at"),
            cancelled_at=row.get("cancelled_at"),
            failed_at=row.get("failed_at"),
        )


def _looks_like_open_goal_conflict(exc: IntegrityError) -> bool:
    message = str(exc).lower()
    return "uq_goal_runs_one_open_per_conversation" in message
