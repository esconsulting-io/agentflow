"""Persistence service for conversational goals."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from framework.batch.goal_progress_jobs import enqueue_goal_progress_follow_up
from framework.batch.goal_timer_jobs import goal_timer_job_id, timed_branch_ids
from framework.batch.job_cancellation import mark_cancelled
from framework.conversations.system_events import write_system_event, write_system_event_in_session
from framework.database import clock as database_clock, goal_vocabulary
from framework.database.base import GOAL_MARKER_SOURCE_TYPE
from framework.database.connection import get_database
from framework.database.conversation_stream_notifications import notify_conversation_stream_changed
from framework.goals.conversation_markers import (
    ATTENTION_REMINDER_ACTOR_ID,
    goal_attention_marker_id,
    goal_user_attention_marker_kind,
)
from framework.goals.conversation_parts import (
    goal_completed_part_id,
    goal_duration_label,
    goal_duration_seconds,
    goal_transition_part_id,
)
from framework.goals.errors import (
    ActiveGoalConflictError,
    GoalAttentionEpisodeConflictError,
    GoalContinuationFollowUpEnqueueError,
    GoalDeadlineNotFutureError,
    GoalNotFoundError,
    GoalServiceError,
    GoalVersionConflictError,
)
from framework.goals.metadata import (
    GOAL_JOURNAL_METADATA_KEY,
)
from framework.goals.models import (
    GOAL_ACTIVE_STATUSES,
    GOAL_JOURNAL_MAX_CHARS,
    GOAL_TERMINAL_STATUSES,
    GoalCheckpoint,
    GoalContinuationCreate,
    GoalContinuationData,
    GoalContinuationRequest,
    GoalCreate,
    GoalCriterionDraft,
    GoalCriterionUpdate,
    GoalDetailsUpdate,
    GoalEventData,
    GoalEvidence,
    GoalRunData,
    GoalSnapshot,
    goal_status_for_checkpoint,
    merge_json_objects,
    validate_completed_checkpoint,
    validate_goal_transition,
)
from framework.goals.outbound_actions import reject_reserved_goal_autonomy_metadata
from framework.goals.service_support import (
    GoalCheckpointMutation as _GoalCheckpointMutation,
    GoalContinuationMutation as _GoalContinuationMutation,
    GoalContinuationRequestMutation as _GoalContinuationRequestMutation,
    GoalContinuationRequestRecord,
    canonical_json_dumps,
    continuation_request_transition_event_type,
    criterion_update_payload,
    log_goal_state_change,
    looks_like_open_goal_conflict,
    new_goal_record_id,
    reject_attention_reminder_metadata,
    validate_continuation_actor,
)
from framework.goals.store import (
    GOAL_STATE_DIGEST_METADATA_KEY,
    GoalStore,
)
from framework.goals.transition_events import GoalTransitionState, render_goal_transition
from framework.goals.wake_types import WakeReason, continuation_wake_event_type
from framework.models.system_events import OpenConversationGoalSystemEventAction, SystemEventKind
from framework.observability.enhanced_logger import get_logger
from framework.services.goal_continuation_jobs import enqueue_goal_continuation_follow_up
from framework.services.goal_workflow_cancellation import cancel_goal_external_wait_best_effort
from framework.utils.datetime_utils import as_utc_aware
from framework.utils.db_session import session_scope, write_scope
from framework.utils.validation import is_exact_str

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()

_ACTIVE_STATUS_SQL = "(" + ", ".join(f"'{status}'" for status in goal_vocabulary.GOAL_ACTIVE_STATUS_VALUES) + ")"
_OPEN_STATUS_SQL = "(" + ", ".join(f"'{status}'" for status in goal_vocabulary.GOAL_OPEN_STATUS_VALUES) + ")"
_ACTIVE_GOAL_WHERE_SQL = f"status IN {_ACTIVE_STATUS_SQL} AND archived_at IS NULL"
_OPEN_GOAL_WHERE_SQL = f"status IN {_OPEN_STATUS_SQL} AND archived_at IS NULL"
_GOAL_ID_PREFIX = "goal"
_CONTINUATION_ID_PREFIX = "gcont"
_ACTIVE_CONTINUATION_STATUS_SQL = (
    "(" + ", ".join(f"'{status}'" for status in goal_vocabulary.GOAL_ACTIVE_CONTINUATION_STATUS_VALUES) + ")"
)
_USER_GOAL_ACTION_ACTOR_TYPE = "user"
_ATTENTION_EPISODE_MARKER_SQL = """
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


class GoalService:
    """Create, read, and checkpoint durable conversation goals."""

    @staticmethod
    async def create_goal(payload: GoalCreate) -> GoalSnapshot:
        snapshot, event_sequence = await GoalService._create_goal_transaction(payload)
        log_goal_state_change(
            "Created conversation goal",
            event="goal_created",
            goal_id=snapshot.goal.id,
            conversation_id=payload.conversation_id,
            status=snapshot.goal.status,
            version=snapshot.goal.version,
            event_sequence=event_sequence,
            data={"criteria_count": len(snapshot.criteria)},
        )
        await notify_conversation_stream_changed(payload.conversation_id)
        return snapshot

    @staticmethod
    async def _create_goal_transaction(
        payload: GoalCreate, *, session: AsyncSession | None = None
    ) -> tuple[GoalSnapshot, int]:
        reject_attention_reminder_metadata(payload.metadata)
        goal_id = new_goal_record_id(_GOAL_ID_PREFIX)
        db = await get_database()
        try:
            async with write_scope(db, session) as session:
                now = await database_clock.utc_now(session)
                if payload.deadline_at is not None and payload.deadline_at <= now:
                    raise GoalDeadlineNotFutureError()
                existing = await session.execute(
                    sa.text(
                        f"""
                        SELECT id
                        FROM goal_runs
                        WHERE conversation_id = :conversation_id
                          AND {_OPEN_GOAL_WHERE_SQL}
                        LIMIT 1
                        """  # noqa: S608  # QRY-5[module-constant]: _OPEN_GOAL_WHERE_SQL is a module constant built from goal_vocabulary.GOAL_OPEN_STATUS_VALUES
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
                        "extra_metadata": canonical_json_dumps(payload.metadata),
                        "created_at": now,
                        "updated_at": now,
                    },
                )

                await GoalStore.insert_criteria(
                    session,
                    goal_id=goal_id,
                    criteria=payload.criteria,
                    start_ordinal=0,
                    now=now,
                )

                event_sequence = await GoalStore.append_event(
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
                await GoalStore.refresh_conversation_goal_summary(
                    session,
                    conversation_id=payload.conversation_id,
                    goal_id=goal_id,
                    status="in_progress",
                    version=1,
                    event_sequence=event_sequence,
                    now=now,
                )
                snapshot = await GoalStore.fetch_snapshot(session, goal_id)
                after_state = await GoalStore.capture_transition_state(session, goal_id, snapshot=snapshot)
                await GoalService._write_goal_transition_event(
                    session,
                    event_type="created",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                return snapshot, event_sequence
        except IntegrityError as exc:
            if looks_like_open_goal_conflict(exc):
                raise ActiveGoalConflictError(
                    f"Conversation {payload.conversation_id} already has an open goal"
                ) from exc
            exc.add_note(f"Failed to create goal for conversation {payload.conversation_id}")
            raise
        except (ActiveGoalConflictError, GoalServiceError, GoalNotFoundError):
            raise
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to create goal for conversation {payload.conversation_id}")
            raise

    @staticmethod
    async def get_goal(goal_id: str, *, session: AsyncSession | None = None) -> GoalSnapshot | None:
        db = await get_database()
        async with session_scope(db, session) as read_session:
            return await GoalStore.fetch_optional_snapshot(read_session, goal_id)

    @staticmethod
    async def get_active_goal(conversation_id: str, *, session: AsyncSession | None = None) -> GoalSnapshot | None:
        db = await get_database()
        async with session_scope(db, session) as read_session:
            result = await read_session.execute(
                sa.text(
                    f"""
                    SELECT id
                    FROM goal_runs
                    WHERE conversation_id = :conversation_id
                      AND {_ACTIVE_GOAL_WHERE_SQL}
                    ORDER BY updated_at DESC, created_at DESC
                    LIMIT 1
                    """  # noqa: S608  # QRY-5[module-constant]: _ACTIVE_GOAL_WHERE_SQL is a module constant built from goal_vocabulary.GOAL_ACTIVE_STATUS_VALUES
                ),
                {"conversation_id": conversation_id},
            )
            goal_id = result.scalar_one_or_none()
            if goal_id is None:
                return None
            return await GoalStore.fetch_snapshot(read_session, str(goal_id))

    @staticmethod
    async def get_latest_conversation_goal(
        conversation_id: str, *, session: AsyncSession | None = None
    ) -> GoalSnapshot | None:
        db = await get_database()
        async with session_scope(db, session) as read_session:
            result = await read_session.execute(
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
            return await GoalStore.fetch_snapshot(read_session, str(goal_id))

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
        snapshot, event_sequence, closed_continuations = await GoalService._archive_goal_transaction(
            conversation_id, user_id=user_id, status_message=status_message
        )
        log_goal_state_change(
            "Archived conversation goal",
            event="goal_archived",
            goal_id=snapshot.goal.id,
            conversation_id=snapshot.goal.conversation_id,
            status=snapshot.goal.status,
            version=snapshot.goal.version,
            event_sequence=event_sequence,
            data={"actor_type": _USER_GOAL_ACTION_ACTOR_TYPE, "actor_id": user_id},
        )
        await notify_conversation_stream_changed(snapshot.goal.conversation_id)
        await GoalService._cancel_transports_for_closed_continuations(
            closed_continuations, reason="AgentFlow goal archived."
        )
        return snapshot

    @staticmethod
    async def _archive_goal_transaction(
        conversation_id: str, *, user_id: str, status_message: str | None, session: AsyncSession | None = None
    ) -> tuple[GoalSnapshot, int, list[GoalContinuationData]]:
        db = await get_database()
        try:
            async with write_scope(db, session) as session:
                now = await database_clock.utc_now(session)
                goal = await GoalStore.fetch_latest_unarchived_goal_for_update(session, conversation_id)
                next_version = goal.version + 1
                archived_goal = await GoalStore.archive_goal_run(
                    session,
                    goal=goal,
                    version=next_version,
                    status_message=status_message or "Archived by user.",
                    now=now,
                )
                closed_continuations = (
                    await GoalStore.close_open_continuations(session, goal_id=goal.id, status="cancelled", now=now)
                    or []
                )
                event_sequence = await GoalStore.append_event(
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
                await GoalStore.refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal.id,
                    status=archived_goal.status,
                    version=archived_goal.version,
                    event_sequence=event_sequence,
                    now=now,
                    remember_as_last=False,
                )
                await GoalStore.project_goal_attention_marker(session, goal=archived_goal, now=now)
                snapshot = await GoalStore.fetch_snapshot(session, goal.id)
                after_state = await GoalStore.capture_transition_state(session, goal.id, snapshot=snapshot)
                await GoalService._write_goal_transition_event(
                    session,
                    event_type="archived",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                return snapshot, event_sequence, closed_continuations
        except (GoalNotFoundError, GoalServiceError):
            raise
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to archive goal for conversation {conversation_id}")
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
        snapshot, event_sequence, from_status = await GoalService._reopen_goal_transaction(
            conversation_id,
            triggered_by_id=triggered_by_id,
            status_message=status_message,
            evidence=evidence,
            triggered_by_type=triggered_by_type,
        )
        log_goal_state_change(
            "Reopened conversation goal",
            event="goal_reopened",
            goal_id=snapshot.goal.id,
            conversation_id=snapshot.goal.conversation_id,
            status=snapshot.goal.status,
            version=snapshot.goal.version,
            event_sequence=event_sequence,
            data={
                "from_status": from_status,
                "triggered_by_type": triggered_by_type,
                "triggered_by_id": triggered_by_id,
            },
        )
        await notify_conversation_stream_changed(snapshot.goal.conversation_id)
        await enqueue_goal_progress_follow_up(snapshot=snapshot, reason_key="reopened", run_user_id=run_user_id)
        return snapshot

    @staticmethod
    async def _reopen_goal_transaction(
        conversation_id: str,
        *,
        triggered_by_id: str,
        status_message: str,
        evidence: Sequence[GoalEvidence],
        triggered_by_type: str,
        session: AsyncSession | None = None,
    ) -> tuple[GoalSnapshot, int, str]:
        db = await get_database()
        try:
            async with write_scope(db, session) as session:
                now = await database_clock.utc_now(session)
                goal = await GoalStore.fetch_latest_unarchived_goal_for_update(session, conversation_id)
                if goal.status not in GOAL_TERMINAL_STATUSES:
                    raise GoalServiceError(f"Cannot reopen goal {goal.id} while it is {goal.status}")

                next_version = goal.version + 1
                updated_goal = await GoalStore.reopen_goal_run(
                    session,
                    goal=goal,
                    version=next_version,
                    status_message=status_message,
                    now=now,
                )
                event_sequence = await GoalStore.append_event(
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
                await GoalStore.refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal.id,
                    status=updated_goal.status,
                    version=updated_goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
                await GoalStore.project_goal_attention_marker(
                    session,
                    goal=updated_goal,
                    now=now,
                )
                snapshot = await GoalStore.fetch_snapshot(session, goal.id)
                after_state = await GoalStore.capture_transition_state(session, goal.id, snapshot=snapshot)
                await GoalService._write_goal_transition_event(
                    session,
                    event_type="reopened",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                return snapshot, event_sequence, goal.status
        except (GoalNotFoundError, GoalServiceError):
            raise
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to reopen goal for conversation {conversation_id}")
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
        snapshot, event_sequence, added_count = await GoalService._update_goal_criteria_transaction(
            goal_id,
            expected_version=expected_version,
            triggered_by_id=triggered_by_id,
            summary=summary,
            added_criteria=added_criteria,
            criterion_updates=criterion_updates,
            evidence=evidence,
            idempotency_key=idempotency_key,
        )
        if event_sequence is not None:
            log_goal_state_change(
                "Updated goal criteria",
                event="goal_criteria_updated",
                goal_id=goal_id,
                conversation_id=snapshot.goal.conversation_id,
                status=snapshot.goal.status,
                version=snapshot.goal.version,
                event_sequence=event_sequence,
                data={
                    "criteria_added_count": added_count,
                    "criteria_update_count": len(criterion_updates),
                    "triggered_by_id": triggered_by_id,
                },
            )
            await notify_conversation_stream_changed(snapshot.goal.conversation_id)
        return snapshot

    @staticmethod
    async def _update_goal_criteria_transaction(
        goal_id: str,
        *,
        expected_version: int,
        triggered_by_id: str | None,
        summary: str,
        added_criteria: Sequence[GoalCriterionDraft],
        criterion_updates: Sequence[GoalCriterionUpdate],
        evidence: Sequence[GoalEvidence],
        idempotency_key: str | None,
        session: AsyncSession | None = None,
    ) -> tuple[GoalSnapshot, int | None, int]:
        db = await get_database()
        try:
            async with write_scope(db, session) as session:
                now = await database_clock.utc_now(session)
                goal = await GoalStore.fetch_goal_for_update(session, goal_id)
                if goal.archived_at is not None:
                    raise GoalServiceError("Archived goals cannot be updated")
                if goal.status not in GOAL_ACTIVE_STATUSES:
                    raise GoalServiceError(f"Cannot update criteria while goal {goal.id} is {goal.status}")
                if idempotency_key is not None and await GoalStore.has_event_idempotency_key(
                    session,
                    goal_id=goal_id,
                    idempotency_key=idempotency_key,
                ):
                    return await GoalStore.fetch_snapshot(session, goal_id), None, 0
                if goal.version != expected_version:
                    raise GoalVersionConflictError(goal_id, expected_version, goal.version)

                criteria = await GoalStore.fetch_criteria_for_update(session, goal_id)
                criteria_by_id = {criterion.id: criterion for criterion in criteria}
                for criterion_update in criterion_updates:
                    if criterion_update.criterion_id not in criteria_by_id:
                        raise GoalServiceError(
                            f"Criterion {criterion_update.criterion_id} does not belong to goal {goal_id}"
                        )

                next_ordinal = max((criterion.ordinal for criterion in criteria), default=-1) + 1
                inserted_criteria = await GoalStore.insert_criteria(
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

                await GoalStore.apply_criterion_updates(
                    session,
                    criteria=criteria,
                    updates=criterion_updates,
                    now=now,
                )

                next_version = goal.version + 1
                updated_goal = await GoalStore.bump_goal_version_for_criteria_update(
                    session,
                    goal=goal,
                    version=next_version,
                    summary=summary,
                    now=now,
                )
                event_payload: dict[str, Any] = {"summary": summary}
                if added_payload:
                    event_payload["criteria_added"] = added_payload
                criterion_updates_json = criterion_update_payload(criterion_updates)
                if criterion_updates_json:
                    event_payload["criterion_updates"] = criterion_updates_json
                event_sequence = await GoalStore.append_event(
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
                await GoalStore.refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal_id,
                    status=updated_goal.status,
                    version=updated_goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
                await GoalStore.project_goal_attention_marker(
                    session,
                    goal=updated_goal,
                    now=now,
                    resolve_when_absent=False,
                )
                snapshot = await GoalStore.fetch_snapshot(session, goal_id)
                after_state = await GoalStore.capture_transition_state(session, goal_id, snapshot=snapshot)
                await GoalService._write_goal_transition_event(
                    session,
                    event_type="criteria_updated",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                return snapshot, event_sequence, len(added_payload)
        except (GoalNotFoundError, GoalServiceError, GoalVersionConflictError):
            raise
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to update criteria for goal {goal_id}")
            raise

    @staticmethod
    async def update_goal_details(goal_id: str, payload: GoalDetailsUpdate) -> GoalSnapshot:
        """Update objective, deadline, or definition metadata without changing lifecycle status."""
        if payload.actor_type != "user":
            reject_reserved_goal_autonomy_metadata(payload.metadata)
        reject_attention_reminder_metadata(payload.metadata)
        snapshot, event_sequence, updated_fields = await GoalService._update_goal_details_transaction(goal_id, payload)
        if event_sequence is not None:
            log_goal_state_change(
                "Updated goal details",
                event="goal_details_updated",
                goal_id=goal_id,
                conversation_id=snapshot.goal.conversation_id,
                status=snapshot.goal.status,
                version=snapshot.goal.version,
                event_sequence=event_sequence,
                data={"actor_type": payload.actor_type, "actor_id": payload.actor_id, "updated_fields": updated_fields},
            )
            await notify_conversation_stream_changed(snapshot.goal.conversation_id)
        return snapshot

    @staticmethod
    async def _update_goal_details_transaction(
        goal_id: str, payload: GoalDetailsUpdate, *, session: AsyncSession | None = None
    ) -> tuple[GoalSnapshot, int | None, list[str]]:
        db = await get_database()
        try:
            async with write_scope(db, session) as session:
                now = await database_clock.utc_now(session)
                if payload.deadline_at is not None and payload.deadline_at <= now:
                    raise GoalDeadlineNotFutureError()
                goal = await GoalStore.fetch_goal_for_update(session, goal_id)
                if goal.archived_at is not None:
                    raise GoalServiceError("Archived goals cannot be updated")
                if goal.status not in goal_vocabulary.GOAL_OPEN_STATUS_VALUES:
                    raise GoalServiceError(f"Cannot update details while goal {goal.id} is {goal.status}")
                if payload.idempotency_key is not None and await GoalStore.has_event_idempotency_key(
                    session,
                    goal_id=goal_id,
                    idempotency_key=payload.idempotency_key,
                ):
                    return await GoalStore.fetch_snapshot(session, goal_id), None, []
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
                        "extra_metadata": canonical_json_dumps(next_metadata),
                        "updated_at": now,
                    },
                )
                updated_goal = GoalStore.goal_from_row(result.mappings().one())

                updates: dict[str, Any] = {}
                if payload.objective is not None:
                    updates["objective"] = payload.objective
                if payload.clear_deadline or payload.deadline_at is not None:
                    updates["deadline_at"] = next_deadline_at.isoformat() if next_deadline_at is not None else None
                if payload.metadata:
                    updates["metadata"] = payload.metadata

                event_sequence = await GoalStore.append_event(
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
                await GoalStore.refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal_id,
                    status=updated_goal.status,
                    version=updated_goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
                await GoalStore.project_goal_attention_marker(
                    session,
                    goal=updated_goal,
                    now=now,
                    resolve_when_absent=False,
                )
                snapshot = await GoalStore.fetch_snapshot(session, goal_id)
                after_state = await GoalStore.capture_transition_state(session, goal_id, snapshot=snapshot)
                await GoalService._write_goal_transition_event(
                    session,
                    event_type="details_updated",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                return snapshot, event_sequence, sorted(updates.keys())
        except (GoalNotFoundError, GoalServiceError, GoalVersionConflictError):
            raise
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to update details for goal {goal_id}")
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
        snapshot, event_sequence = await GoalService._update_goal_journal_transaction(
            goal_id, expected_version, triggered_by_id, summary, journal, idempotency_key
        )
        if event_sequence is not None:
            log_goal_state_change(
                "Updated goal journal",
                event="goal_journal_updated",
                goal_id=goal_id,
                conversation_id=snapshot.goal.conversation_id,
                status=snapshot.goal.status,
                version=snapshot.goal.version,
                event_sequence=event_sequence,
                data={"triggered_by_id": triggered_by_id, "journal_length": len(journal)},
            )
            await notify_conversation_stream_changed(snapshot.goal.conversation_id)
        return snapshot

    @staticmethod
    async def _update_goal_journal_transaction(
        goal_id: str,
        expected_version: int,
        triggered_by_id: str | None,
        summary: str,
        journal: str,
        idempotency_key: str | None,
        *,
        session: AsyncSession | None = None,
    ) -> tuple[GoalSnapshot, int | None]:
        db = await get_database()
        try:
            async with write_scope(db, session) as session:
                now = await database_clock.utc_now(session)
                goal = await GoalStore.fetch_goal_for_update(session, goal_id)
                if goal.archived_at is not None:
                    raise GoalServiceError("Archived goals cannot update journal")
                if goal.status not in GOAL_ACTIVE_STATUSES:
                    raise GoalServiceError(f"Cannot update journal while goal {goal.id} is {goal.status}")
                if idempotency_key is not None and await GoalStore.has_event_idempotency_key(
                    session,
                    goal_id=goal_id,
                    idempotency_key=idempotency_key,
                ):
                    return await GoalStore.fetch_snapshot(session, goal_id), None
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
                        "extra_metadata": canonical_json_dumps(metadata),
                        "updated_at": now,
                    },
                )
                updated_goal = GoalStore.goal_from_row(result.mappings().one())
                event_sequence = await GoalStore.append_event(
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
                await GoalStore.refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal_id,
                    status=updated_goal.status,
                    version=updated_goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
                await GoalStore.project_goal_attention_marker(
                    session,
                    goal=updated_goal,
                    now=now,
                    resolve_when_absent=False,
                )
                snapshot = await GoalStore.fetch_snapshot(session, goal_id)
                after_state = await GoalStore.capture_transition_state(session, goal_id, snapshot=snapshot)
                await GoalService._write_goal_transition_event(
                    session,
                    event_type="journal_updated",
                    after=after_state,
                    event_sequence=event_sequence,
                )
                return snapshot, event_sequence
        except (GoalNotFoundError, GoalServiceError, GoalVersionConflictError):
            raise
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to update journal for goal {goal_id}")
            raise

    @staticmethod
    async def _transition_current_open_goal(
        conversation_id: str,
        *,
        user_id: str,
        event_type: goal_vocabulary.GoalEventType,
        to_status: goal_vocabulary.GoalRunStatus,
        allowed_statuses: frozenset[str],
        status_message: str,
        close_active_continuations: bool,
    ) -> GoalSnapshot:
        snapshot, event_sequence, from_status, closed_continuations = await GoalService._transition_goal_transaction(
            conversation_id,
            user_id=user_id,
            event_type=event_type,
            to_status=to_status,
            allowed_statuses=allowed_statuses,
            status_message=status_message,
            close_active_continuations=close_active_continuations,
        )
        log_goal_state_change(
            "Updated conversation goal lifecycle",
            event=f"goal_{event_type}",
            goal_id=snapshot.goal.id,
            conversation_id=snapshot.goal.conversation_id,
            status=snapshot.goal.status,
            version=snapshot.goal.version,
            event_sequence=event_sequence,
            data={
                "from_status": from_status,
                "to_status": to_status,
                "actor_type": _USER_GOAL_ACTION_ACTOR_TYPE,
                "actor_id": user_id,
            },
        )
        await notify_conversation_stream_changed(snapshot.goal.conversation_id)
        await GoalService._cancel_transports_for_closed_continuations(
            closed_continuations,
            reason=f"AgentFlow goal {event_type}.",
        )
        return snapshot

    @staticmethod
    async def _transition_goal_transaction(
        conversation_id: str,
        *,
        user_id: str,
        event_type: goal_vocabulary.GoalEventType,
        to_status: goal_vocabulary.GoalRunStatus,
        allowed_statuses: frozenset[str],
        status_message: str,
        close_active_continuations: bool,
        session: AsyncSession | None = None,
    ) -> tuple[GoalSnapshot, int, str, list[GoalContinuationData]]:
        closed_continuations: list[GoalContinuationData] = []
        db = await get_database()
        try:
            async with write_scope(db, session) as session:
                now = await database_clock.utc_now(session)
                goal = await GoalStore.fetch_current_open_goal_for_update(session, conversation_id)
                if goal.status not in allowed_statuses:
                    raise GoalServiceError(f"Cannot {event_type} goal {goal.id} while it is {goal.status}")

                next_version = goal.version + 1
                updated_goal = await GoalStore.update_goal_run(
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
                        await GoalStore.close_open_continuations(session, goal_id=goal.id, status="cancelled", now=now)
                        or []
                    )

                event_sequence = await GoalStore.append_event(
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
                await GoalStore.refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal.id,
                    status=updated_goal.status,
                    version=updated_goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
                await GoalStore.project_goal_attention_marker(session, goal=updated_goal, now=now)
                snapshot = await GoalStore.fetch_snapshot(session, goal.id)
                after_state = await GoalStore.capture_transition_state(session, goal.id, snapshot=snapshot)
                await GoalService._write_goal_transition_event(
                    session,
                    event_type=event_type,
                    after=after_state,
                    event_sequence=event_sequence,
                )
                return snapshot, event_sequence, goal.status, closed_continuations
        except (GoalNotFoundError, GoalServiceError):
            raise
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to {event_type} goal for conversation {conversation_id}")
            raise

    @staticmethod
    async def create_continuation(payload: GoalContinuationCreate) -> GoalContinuationData:
        try:
            mutation = await GoalService._create_continuation_transaction(payload)
            await GoalService._publish_continuation_creation(mutation)
            return mutation.continuation
        except (GoalNotFoundError, GoalServiceError):
            raise
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to create continuation for goal {payload.goal_id}")
            raise

    @staticmethod
    async def _create_continuation_transaction(
        payload: GoalContinuationCreate, *, session: AsyncSession | None = None
    ) -> _GoalContinuationMutation:
        async with write_scope(await get_database(), session) as session:
            return await GoalService._create_continuation_in_session(session, payload)

    @staticmethod
    async def _create_continuation_in_session(
        session: Any, payload: GoalContinuationCreate
    ) -> _GoalContinuationMutation:
        """Apply the mutation in the caller's transaction; publish after its commit."""
        reject_reserved_goal_autonomy_metadata(payload.metadata)
        now = await database_clock.utc_now(session)
        continuation_id = new_goal_record_id(_CONTINUATION_ID_PREFIX)
        goal = await GoalStore.fetch_goal_for_update(session, payload.goal_id)
        if goal.archived_at is not None or goal.status not in GOAL_ACTIVE_STATUSES:
            raise GoalServiceError(f"Cannot create a continuation while goal {goal.id} is {goal.status}")

        if payload.idempotency_key is not None:
            existing = await GoalStore.fetch_continuation_by_idempotency_key(
                session,
                goal_id=goal.id,
                idempotency_key=payload.idempotency_key,
            )
            if existing is not None:
                if existing.status not in goal_vocabulary.GOAL_ACTIVE_CONTINUATION_STATUS_VALUES:
                    raise GoalServiceError(f"Goal continuation {existing.id} already exists but is {existing.status}")
                return _GoalContinuationMutation(existing, goal, None)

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
                "expected_fire_at": as_utc_aware(payload.expected_fire_at)
                if payload.expected_fire_at is not None
                else None,
                "health_check_at": as_utc_aware(payload.health_check_at)
                if payload.health_check_at is not None
                else None,
                "expected_event": canonical_json_dumps(payload.expected_event),
                "idempotency_key": payload.idempotency_key,
                "extra_metadata": canonical_json_dumps(payload.metadata),
                "created_at": now,
                "updated_at": now,
            },
        )
        continuation = GoalStore.continuation_from_row(result.mappings().one())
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
        event_sequence = await GoalStore.append_event(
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
        await GoalStore.refresh_conversation_goal_summary(
            session,
            conversation_id=goal.conversation_id,
            goal_id=goal.id,
            status=goal.status,
            version=goal.version,
            event_sequence=event_sequence,
            now=now,
        )
        after_state = await GoalStore.capture_transition_state(session, goal.id)
        await GoalService._write_goal_transition_event(
            session,
            event_type="continuation_started",
            after=after_state,
            event_sequence=event_sequence,
        )
        return _GoalContinuationMutation(continuation, goal, event_sequence)

    @staticmethod
    async def _publish_continuation_creation(mutation: _GoalContinuationMutation) -> None:
        if mutation.event_sequence is None:
            return
        log_goal_state_change(
            "Started goal continuation",
            event="goal_continuation_started",
            goal_id=mutation.goal.id,
            conversation_id=mutation.goal.conversation_id,
            status=mutation.goal.status,
            version=mutation.goal.version,
            event_sequence=mutation.event_sequence,
            data={
                "continuation_id": mutation.continuation.id,
                "workflow_id": mutation.continuation.workflow_id,
                "workflow_run_id": mutation.continuation.workflow_run_id,
            },
        )
        await notify_conversation_stream_changed(mutation.goal.conversation_id)

    @staticmethod
    async def has_active_continuation(goal_id: str, *, session: AsyncSession | None = None) -> bool:
        db = await get_database()
        async with session_scope(db, session) as read_session:
            result = await read_session.execute(
                sa.text(
                    "SELECT EXISTS (SELECT FROM goal_continuations "  # noqa: S608  # QRY-5[module-constant]: _ACTIVE_CONTINUATION_STATUS_SQL is a module constant of goal_vocabulary.GOAL_ACTIVE_CONTINUATION_STATUS_VALUES
                    f"WHERE goal_id = :goal_id AND status IN {_ACTIVE_CONTINUATION_STATUS_SQL})"
                ),
                {"goal_id": goal_id},
            )
            return result.scalar_one()

    @staticmethod
    async def list_continuations(
        goal_id: str, *, limit: int = 20, session: AsyncSession | None = None
    ) -> list[GoalContinuationData]:
        if limit <= 0 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        db = await get_database()
        async with session_scope(db, session) as read_session:
            result = await read_session.execute(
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
            return [GoalStore.continuation_from_row(row) for row in result.mappings().all()]

    @staticmethod
    async def get_continuation(continuation_id: str, *, session: AsyncSession | None = None) -> GoalContinuationData:
        db = await get_database()
        async with session_scope(db, session) as read_session:
            result = await read_session.execute(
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
            return GoalStore.continuation_from_row(row)

    @staticmethod
    async def close_continuation(
        continuation_id: str,
        *,
        status: goal_vocabulary.GoalContinuationStatus,
        actor_type: goal_vocabulary.GoalActorType,
        actor_id: str,
    ) -> GoalContinuationData | None:
        """Close one active continuation after its external owner fails or is cancelled."""
        validate_continuation_actor(actor_type, actor_id)
        if status not in {"cancelled", "failed"}:
            raise GoalServiceError("continuation close status must be 'cancelled' or 'failed'")
        closed = await GoalService._close_continuation_transaction(
            continuation_id, status=status, actor_type=actor_type, actor_id=actor_id
        )
        if closed is None:
            return None
        continuation, goal, event_sequence, previous_status = closed
        log_goal_state_change(
            "Closed goal continuation",
            event="goal_continuation_closed",
            goal_id=continuation.goal_id,
            conversation_id=continuation.conversation_id,
            status=goal.status,
            version=goal.version,
            event_sequence=event_sequence,
            data={
                "continuation_id": continuation.id,
                "previous_status": previous_status,
                "continuation_status": continuation.status,
            },
        )
        await notify_conversation_stream_changed(continuation.conversation_id)
        await GoalService._cancel_transports_for_closed_continuations(
            [continuation],
            reason=f"AgentFlow goal continuation {status}.",
        )
        return continuation

    @staticmethod
    async def _close_continuation_transaction(
        continuation_id: str,
        *,
        status: goal_vocabulary.GoalContinuationStatus,
        actor_type: goal_vocabulary.GoalActorType,
        actor_id: str,
        session: AsyncSession | None = None,
    ) -> tuple[GoalContinuationData, GoalRunData, int, str] | None:
        db = await get_database()
        try:
            async with write_scope(db, session) as session:
                now = await database_clock.utc_now(session)
                existing = await GoalStore.fetch_continuation_for_update(session, continuation_id)
                after_state: GoalTransitionState | None = None
                continuation = await GoalStore.close_continuation(
                    session,
                    continuation_id=continuation_id,
                    status=status,
                    now=now,
                )
                if continuation is not None:
                    goal = await GoalStore.fetch_goal_for_update(session, continuation.goal_id)
                    event_sequence = await GoalStore.append_continuation_closed_event(
                        session,
                        goal=goal,
                        continuation=continuation,
                        previous_status=existing.status,
                        actor_type=actor_type,
                        actor_id=actor_id,
                        now=now,
                    )
                    await GoalStore.refresh_conversation_goal_summary(
                        session,
                        conversation_id=continuation.conversation_id,
                        goal_id=continuation.goal_id,
                        status=goal.status,
                        version=goal.version,
                        event_sequence=event_sequence,
                        now=now,
                    )
                    after_state = await GoalStore.capture_transition_state(session, continuation.goal_id)
                    await GoalService._write_goal_transition_event(
                        session,
                        event_type="continuation_closed",
                        after=after_state,
                        event_sequence=event_sequence,
                    )
                    return continuation, goal, event_sequence, existing.status
                return None
        except GoalServiceError:
            raise
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to close goal continuation {continuation_id}")
            raise

    @staticmethod
    async def record_continuation_workflow_link(
        continuation_id: str,
        *,
        workflow_id: str,
        workflow_run_id: str,
        session: Any | None = None,
    ) -> GoalContinuationData:
        """Persist both external workflow ids returned by a generated primitive."""
        for field_name, value in (("workflow_id", workflow_id), ("workflow_run_id", workflow_run_id)):
            if not is_exact_str(value):
                raise GoalServiceError(f"{field_name} must be a non-empty exact string")
        if session is not None:
            now = await database_clock.utc_now(session)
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
                    """  # noqa: S608  # QRY-5[module-constant]: _ACTIVE_CONTINUATION_STATUS_SQL is a module constant of goal_vocabulary.GOAL_ACTIVE_CONTINUATION_STATUS_VALUES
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
            continuation = GoalStore.continuation_from_row(row)
            return continuation
        db = await get_database()
        async with write_scope(db, None) as owned:
            return await GoalService.record_continuation_workflow_link(
                continuation_id, workflow_id=workflow_id, workflow_run_id=workflow_run_id, session=owned
            )

    @staticmethod
    async def record_continuation_request(
        continuation_id: str,
        payload: GoalContinuationRequest,
        *,
        goal_id: str,
        wake_reason: WakeReason,
    ) -> GoalContinuationRequestRecord:
        mutation = await GoalService._record_continuation_request_transaction(
            continuation_id, payload, goal_id=goal_id, feature_enabled=True, wake_reason=wake_reason
        )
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
        mutation = await GoalService._record_continuation_request_transaction(
            continuation_id,
            payload,
            goal_id=goal_id,
            feature_enabled=feature_enabled,
            wake_reason=wake_reason,
            enqueue_follow_up=True,
        )
        await GoalService._publish_continuation_request_commit(mutation)
        if mutation.closed_continuation is not None:
            await GoalService._cancel_transports_for_closed_continuations(
                [mutation.closed_continuation],
                reason="AgentFlow goal wait completed.",
                winning_timer_job_id=winning_timer_job_id,
            )
        return mutation.record

    @staticmethod
    async def _record_continuation_request_transaction(
        continuation_id: str,
        payload: GoalContinuationRequest,
        *,
        goal_id: str,
        feature_enabled: bool,
        wake_reason: WakeReason,
        enqueue_follow_up: bool = False,
        session: AsyncSession | None = None,
    ) -> _GoalContinuationRequestMutation:
        """Record the callback, and its follow-up job when asked, in one transaction (the caller's when joined)."""
        try:
            async with write_scope(await get_database(), session) as session:
                now = await database_clock.utc_now(session)
                mutation = await GoalService.record_continuation_request_in_session(
                    session,
                    continuation_id=continuation_id,
                    payload=payload,
                    goal_id=goal_id,
                    now=now,
                    feature_enabled=feature_enabled,
                    wake_reason=wake_reason,
                )
                if enqueue_follow_up and mutation.record.should_run_follow_up:
                    owner_user_id = mutation.record.snapshot.goal.created_by_user_id
                    if not owner_user_id:
                        raise GoalServiceError("Goal continuation follow-up requires a goal owner.")
                    try:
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
                return mutation
        except (GoalContinuationFollowUpEnqueueError, GoalNotFoundError, GoalServiceError):
            raise
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to record request for goal continuation {continuation_id}")
            raise

    @staticmethod
    async def record_continuation_request_in_session(
        session: Any,
        *,
        continuation_id: str,
        payload: GoalContinuationRequest,
        goal_id: str,
        now: datetime,
        feature_enabled: bool,
        wake_reason: WakeReason,
    ) -> _GoalContinuationRequestMutation:
        """Record a continuation wake inside the caller's transaction; the caller commits and publishes."""
        # Serializes callback event decisions for this continuation; same-key retries can still re-run
        # the follow-up if a prior recorded callback failed after commit.
        continuation = await GoalStore.fetch_continuation_for_update(session, continuation_id)
        goal = await GoalStore.fetch_goal_for_update(session, continuation.goal_id)
        if goal.id != goal_id or goal.conversation_id != continuation.conversation_id:
            raise GoalNotFoundError(f"Continuation {continuation_id} not found")

        existing_event = await GoalStore.fetch_event_by_idempotency_key(
            session, goal_id=goal.id, idempotency_key=payload.idempotency_key
        )
        if existing_event is not None:
            return await GoalService._replay_continuation_request_in_session(
                session, goal=goal, continuation=continuation, existing_event=existing_event, payload=payload, now=now
            )

        event_type, ignore_reason = continuation_wake_event_type(
            goal=goal, continuation=continuation, payload=payload, reason=wake_reason, feature_enabled=feature_enabled
        )
        event_payload: dict[str, Any] = {"continuation_id": continuation.id}
        if payload.summary is not None:
            event_payload["summary"] = payload.summary
        if payload.metadata:
            event_payload["metadata"] = payload.metadata
        if event_type == "continuation_ignored":
            event_payload["reason"] = ignore_reason

        actor_id = validate_continuation_actor(
            payload.actor_type, payload.actor_id or continuation.workflow_run_id or continuation.workflow_id
        )
        event_sequence = await GoalStore.append_event(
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
            closed = await GoalService._complete_requested_continuation(
                session, goal, continuation, actor_type=payload.actor_type, actor_id=actor_id, now=now
            )
            if closed is not None:
                closed_continuation, event_sequence = closed
                continuation_status = closed_continuation.status
        if goal.archived_at is None:
            await GoalStore.refresh_conversation_goal_summary(
                session,
                conversation_id=goal.conversation_id,
                goal_id=goal.id,
                status=goal.status,
                version=goal.version,
                event_sequence=event_sequence,
                now=now,
            )
        snapshot = await GoalStore.fetch_snapshot(session, goal.id)
        after_state = await GoalStore.capture_transition_state(session, goal.id, snapshot=snapshot)
        await GoalService._write_goal_transition_event(
            session,
            after=after_state,
            event_sequence=event_sequence,
            event_type=continuation_request_transition_event_type(closed_continuation, event_type),
        )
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
        )

    @staticmethod
    async def _replay_continuation_request_in_session(
        session: Any,
        *,
        goal: GoalRunData,
        continuation: GoalContinuationData,
        existing_event: GoalEventData,
        payload: GoalContinuationRequest,
        now: datetime,
    ) -> _GoalContinuationRequestMutation:
        """Answer a same-key retry from its recorded event, completing a still-open requested continuation."""
        existing_actor_id = validate_continuation_actor(existing_event.actor_type, existing_event.actor_id)
        continuation_status = continuation.status
        event_sequence: int | None = None
        closed_continuation: GoalContinuationData | None = None
        if existing_event.event_type == "continuation_requested":
            closed = await GoalService._complete_requested_continuation(
                session, goal, continuation, actor_type=existing_event.actor_type, actor_id=existing_actor_id, now=now
            )
            if closed is not None:
                closed_continuation, event_sequence = closed
                continuation_status = closed_continuation.status
                await GoalStore.refresh_conversation_goal_summary(
                    session,
                    conversation_id=goal.conversation_id,
                    goal_id=goal.id,
                    status=goal.status,
                    version=goal.version,
                    event_sequence=event_sequence,
                    now=now,
                )
        snapshot = await GoalStore.fetch_snapshot(session, goal.id)
        after_state = await GoalStore.capture_transition_state(session, goal.id, snapshot=snapshot)
        await GoalService._write_goal_transition_event(
            session,
            after=after_state,
            event_sequence=event_sequence,
            event_type=continuation_request_transition_event_type(closed_continuation, None),
        )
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
        )

    @staticmethod
    async def _publish_continuation_request_commit(mutation: _GoalContinuationRequestMutation) -> None:
        if mutation.event_sequence is None:
            return
        record = mutation.record
        snapshot = record.snapshot
        log_goal_state_change(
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
        await notify_conversation_stream_changed(snapshot.goal.conversation_id)

    @staticmethod
    async def get_continuation_request_record(
        continuation_id: str,
        *,
        idempotency_key: str,
        session: AsyncSession | None = None,
    ) -> GoalContinuationRequestRecord:
        db = await get_database()
        try:
            async with write_scope(db, session) as session:
                continuation = await GoalStore.fetch_continuation_for_update(session, continuation_id)
                goal = await GoalStore.fetch_goal_for_update(session, continuation.goal_id)
                if goal.conversation_id != continuation.conversation_id:
                    raise GoalNotFoundError(f"Continuation {continuation_id} not found")
                event = await GoalStore.fetch_event_by_idempotency_key(
                    session,
                    goal_id=goal.id,
                    idempotency_key=idempotency_key,
                )
                if event is None:
                    raise GoalNotFoundError(
                        f"Continuation request {idempotency_key!r} for continuation {continuation_id!r} not found"
                    )
                snapshot = await GoalStore.fetch_snapshot(session, goal.id)
        except (GoalNotFoundError, GoalServiceError):
            raise
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to fetch request for goal continuation {continuation_id}")
            raise

        event_payload = event.payload
        actor_id = validate_continuation_actor(event.actor_type, event.actor_id)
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
        actor_type: goal_vocabulary.GoalActorType,
        actor_id: str,
    ) -> GoalContinuationData | None:
        """Mark an active continuation handled after its follow-up run checkpoints the goal."""
        validate_continuation_actor(actor_type, actor_id)
        completed = await GoalService._complete_continuation_transaction(
            continuation_id, actor_type=actor_type, actor_id=actor_id
        )
        if completed is None:
            return None
        continuation, goal, event_sequence, previous_status = completed
        log_goal_state_change(
            "Completed goal continuation",
            event="goal_continuation_completed",
            goal_id=continuation.goal_id,
            conversation_id=continuation.conversation_id,
            status=goal.status,
            version=goal.version,
            event_sequence=event_sequence,
            data={
                "continuation_id": continuation.id,
                "previous_status": previous_status,
                "continuation_status": continuation.status,
            },
        )
        await notify_conversation_stream_changed(continuation.conversation_id)
        return continuation

    @staticmethod
    async def _complete_continuation_transaction(
        continuation_id: str,
        *,
        actor_type: goal_vocabulary.GoalActorType,
        actor_id: str,
        session: AsyncSession | None = None,
    ) -> tuple[GoalContinuationData, GoalRunData, int, str] | None:
        db = await get_database()
        try:
            async with write_scope(db, session) as session:
                now = await database_clock.utc_now(session)
                existing = await GoalStore.fetch_continuation_for_update(session, continuation_id)
                after_state: GoalTransitionState | None = None
                continuation = await GoalStore.mark_continuation_completed(
                    session,
                    continuation_id=continuation_id,
                    now=now,
                )
                if continuation is not None:
                    goal = await GoalStore.fetch_goal_for_update(session, continuation.goal_id)
                    event_sequence = await GoalStore.append_continuation_closed_event(
                        session,
                        goal=goal,
                        continuation=continuation,
                        previous_status=existing.status,
                        actor_type=actor_type,
                        actor_id=actor_id,
                        now=now,
                    )
                    await GoalStore.refresh_conversation_goal_summary(
                        session,
                        conversation_id=continuation.conversation_id,
                        goal_id=continuation.goal_id,
                        status=goal.status,
                        version=goal.version,
                        event_sequence=event_sequence,
                        now=now,
                    )
                    after_state = await GoalStore.capture_transition_state(session, continuation.goal_id)
                    await GoalService._write_goal_transition_event(
                        session,
                        event_type="continuation_closed",
                        after=after_state,
                        event_sequence=event_sequence,
                    )
                    return continuation, goal, event_sequence, existing.status
                return None
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to complete goal continuation {continuation_id}")
            raise

    @staticmethod
    async def record_checkpoint(
        goal_id: str,
        payload: GoalCheckpoint,
        *,
        expected_attention_episode_started_at: datetime | None = None,
    ) -> GoalSnapshot:
        try:
            mutation = await GoalService._record_checkpoint_transaction(
                goal_id, payload, expected_attention_episode_started_at=expected_attention_episode_started_at
            )
            await GoalService._publish_goal_checkpoint(mutation, payload)
            return mutation.snapshot
        except (GoalNotFoundError, GoalServiceError, GoalVersionConflictError):
            raise
        except SQLAlchemyError as exc:
            exc.add_note(f"Failed to checkpoint goal {goal_id}")
            raise

    @staticmethod
    async def _record_checkpoint_transaction(
        goal_id: str,
        payload: GoalCheckpoint,
        *,
        expected_attention_episode_started_at: datetime | None = None,
        session: AsyncSession | None = None,
    ) -> _GoalCheckpointMutation:
        async with write_scope(await get_database(), session) as session:
            return await GoalService._record_checkpoint_in_session(
                session, goal_id, payload, expected_attention_episode_started_at=expected_attention_episode_started_at
            )

    @staticmethod
    async def _record_checkpoint_in_session(
        session: Any,
        goal_id: str,
        payload: GoalCheckpoint,
        *,
        expected_attention_episode_started_at: datetime | None = None,
    ) -> _GoalCheckpointMutation:
        """Apply the checkpoint in the caller's transaction; publish after its commit."""
        if payload.actor_type != "user":
            reject_reserved_goal_autonomy_metadata(payload.metadata)
        is_attention_reminder = payload.actor_type == "system" and payload.actor_id == ATTENTION_REMINDER_ACTOR_ID
        if not is_attention_reminder:
            reject_attention_reminder_metadata(payload.metadata)
        if is_attention_reminder != (expected_attention_episode_started_at is not None):
            raise GoalServiceError("System reminders require an expected attention episode")
        now = await database_clock.utc_now(session)
        closed_continuations: list[GoalContinuationData] = []
        goal = await GoalStore.fetch_goal_for_update(session, goal_id)
        if goal.archived_at is not None:
            raise GoalServiceError("Archived goals cannot be checkpointed")
        if is_attention_reminder:
            marker_result = await session.execute(
                sa.text(_ATTENTION_EPISODE_MARKER_SQL),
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
                raise GoalAttentionEpisodeConflictError(f"Goal {goal_id} attention episode changed before its reminder")
        if payload.idempotency_key is not None and await GoalStore.has_event_idempotency_key(
            session, goal_id=goal_id, idempotency_key=payload.idempotency_key
        ):
            snapshot = await GoalStore.fetch_snapshot(session, goal_id)
            return _GoalCheckpointMutation(snapshot, goal, None)

        if goal.version != payload.expected_version:
            raise GoalVersionConflictError(goal_id, payload.expected_version, goal.version)

        criteria = await GoalStore.fetch_criteria_for_update(session, goal_id)
        criteria_by_id = {criterion.id: criterion for criterion in criteria}
        for criterion_update in payload.criterion_updates:
            if criterion_update.criterion_id not in criteria_by_id:
                raise GoalServiceError(f"Criterion {criterion_update.criterion_id} does not belong to goal {goal_id}")

        next_status = goal_status_for_checkpoint(payload)
        validate_goal_transition(goal.status, next_status)
        validate_completed_checkpoint(criteria, payload)

        updated_criteria = await GoalStore.apply_criterion_updates(
            session, criteria=criteria, updates=payload.criterion_updates, now=now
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
        criterion_updates_json = criterion_update_payload(payload.criterion_updates)
        if criterion_updates_json:
            event_payload["criterion_updates"] = criterion_updates_json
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
        updated_goal = await GoalStore.update_goal_run(
            session,
            goal=goal,
            status=next_status,
            version=next_version,
            summary=payload.summary,
            status_message=payload.status_message,
            metadata=goal_update_metadata,
            now=now,
        )
        event_sequence = await GoalStore.append_event(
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
        await GoalStore.refresh_conversation_goal_summary(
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
                await GoalStore.close_open_continuations(session, goal_id=goal_id, status="cancelled", now=now) or []
            )
        await GoalStore.project_goal_attention_marker(
            session, goal=updated_goal, marker_kind=user_attention_marker_kind, now=now
        )
        snapshot = await GoalStore.fetch_snapshot(session, goal_id)
        after_state = await GoalStore.capture_transition_state(session, goal_id, snapshot=snapshot)
        await GoalService._write_goal_transition_event(
            session, event_type="checkpointed", after=after_state, event_sequence=event_sequence
        )
        return _GoalCheckpointMutation(snapshot, goal, event_sequence, tuple(closed_continuations))

    @staticmethod
    async def _publish_goal_checkpoint(mutation: _GoalCheckpointMutation, payload: GoalCheckpoint) -> None:
        snapshot, goal = mutation.snapshot, mutation.before
        if mutation.event_sequence is not None:
            log_goal_state_change(
                "Checkpointed conversation goal",
                event="goal_checkpointed",
                goal_id=goal.id,
                conversation_id=goal.conversation_id,
                status=snapshot.goal.status,
                version=snapshot.goal.version,
                event_sequence=mutation.event_sequence,
                data={
                    "outcome": payload.outcome,
                    "from_status": goal.status,
                    "to_status": snapshot.goal.status,
                    "actor_type": payload.actor_type,
                    "actor_id": payload.actor_id,
                    "evidence_count": len(payload.evidence),
                    "criteria_update_count": len(payload.criterion_updates),
                },
            )
        if snapshot.goal.status == "completed":
            await GoalService._add_goal_completed_system_event_best_effort(snapshot.goal)
        if mutation.event_sequence is None:
            return
        await notify_conversation_stream_changed(goal.conversation_id)
        await GoalService._cancel_transports_for_closed_continuations(
            mutation.closed_continuations,
            reason=f"AgentFlow goal checkpointed {snapshot.goal.status}.",
        )

    @staticmethod
    async def reconcile_goal_state_event(snapshot: GoalSnapshot) -> None:
        """Repair an uncertified legacy projection once; modern goal turns perform no history read."""
        if snapshot.goal.transition_event_part_id is None:
            await GoalService._repair_goal_transition_event(snapshot.goal.id)

    @staticmethod
    async def repair_legacy_goal_transition_events(*, limit: int = 25, session: AsyncSession | None = None) -> int:
        """Repair a bounded oldest-first batch; ``session`` serves only the batch read (each repair commits alone)."""
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit must be a positive integer")
        db = await get_database()
        async with session_scope(db, session) as read_session:
            goal_ids = (
                (
                    await read_session.execute(
                        sa.text(
                            "SELECT id FROM goal_runs WHERE transition_event_part_id IS NULL "
                            "ORDER BY created_at,id LIMIT :limit"
                        ),
                        {"limit": limit},
                    )
                )
                .scalars()
                .all()
            )
        repaired = 0
        for goal_id in goal_ids:
            try:
                repaired += await GoalService._repair_goal_transition_event(goal_id)
            except GoalNotFoundError:
                continue
        return repaired

    @staticmethod
    async def _repair_goal_transition_event(goal_id: str) -> bool:
        conversation_id = await GoalService._repair_goal_transition_event_transaction(goal_id)
        if conversation_id is None:
            return False
        await notify_conversation_stream_changed(conversation_id)
        return True

    @staticmethod
    async def _repair_goal_transition_event_transaction(
        goal_id: str, *, session: AsyncSession | None = None
    ) -> str | None:
        """Write the missing transition part; return the conversation to notify, or None when nothing changed."""
        db = await get_database()
        async with write_scope(db, session) as session:
            goal = await GoalStore.fetch_goal_for_update(session, goal_id)
            if goal.transition_event_part_id is not None:
                return None
            state = await GoalStore.capture_transition_state(session, goal_id)
            latest = (
                (
                    await session.execute(
                        sa.text("SELECT * FROM goal_events WHERE goal_id=:id ORDER BY sequence DESC LIMIT 1"),
                        {"id": goal_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if latest is None:
                raise GoalServiceError(f"Goal {goal_id} has no durable transition to repair")
            event = GoalStore.event_from_row(cast(Mapping[str, Any], latest))
            await GoalService._write_goal_transition_event(
                session,
                event_type=event.event_type,
                after=state,
                event_sequence=event.sequence,
            )
        return goal.conversation_id

    @staticmethod
    async def _write_goal_transition_event(
        session: Any,
        *,
        event_type: goal_vocabulary.GoalEventType | None,
        after: GoalTransitionState | None,
        event_sequence: int | None,
    ) -> None:
        """Commit model-visible state and its goal mutation together, or roll both back."""
        if after is None or event_sequence is None or event_type is None:
            return
        goal = after.snapshot.goal
        previous_part_id, previous_digest = await GoalStore.last_persisted_transition_state_digest(session, goal)
        rendered = render_goal_transition(event_type=event_type, previous_state_digest=previous_digest, after=after)
        if rendered is None:
            if previous_part_id is None:
                raise GoalServiceError(f"Goal {goal.id} has a state digest without a transcript event")
            part_id = previous_part_id
        else:
            part_id = goal_transition_part_id(goal.id, event_sequence)
            await write_system_event_in_session(
                await get_database(),
                session,
                conversation_id=goal.conversation_id,
                part_id=part_id,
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
                    GOAL_STATE_DIGEST_METADATA_KEY: rendered.state_digest,
                },
            )
        await GoalStore.mark_transition_projection(session, goal.id, part_id)

    @staticmethod
    async def _add_goal_completed_system_event(goal: GoalRunData) -> None:
        completed_at = goal.completed_at or goal.updated_at
        duration_seconds = goal_duration_seconds(goal.created_at, completed_at)
        duration_label = goal_duration_label(duration_seconds)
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
            part_id=goal_completed_part_id(goal.id),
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
                "Failed to persist goal completion event",
                exc_info=True,
                event="goal_completion_event_failed",
                data={"goal_id": goal.id, "conversation_id": goal.conversation_id, "error_type": type(exc).__name__},
            )

    @staticmethod
    async def list_recent_events(
        goal_id: str,
        *,
        before_sequence: int | None = None,
        limit: int = 20,
        session: AsyncSession | None = None,
    ) -> list[GoalEventData]:
        if limit <= 0 or limit > 500:
            raise ValueError("limit must be between 1 and 500")
        if before_sequence is not None and before_sequence <= 0:
            raise ValueError("before_sequence must be positive")
        db = await get_database()
        async with session_scope(db, session) as read_session:
            result = await read_session.execute(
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
            events = [GoalStore.event_from_row(row) for row in result.mappings().all()]
            return list(reversed(events))

    @staticmethod
    async def get_next_status_event(
        goal_id: str,
        *,
        after_sequence: int,
        session: AsyncSession | None = None,
    ) -> GoalEventData | None:
        if after_sequence <= 0:
            raise ValueError("after_sequence must be positive")
        db = await get_database()
        async with session_scope(db, session) as read_session:
            result = await read_session.execute(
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
            return GoalStore.event_from_row(row) if row is not None else None

    @staticmethod
    async def _complete_requested_continuation(
        session: Any,
        goal: GoalRunData,
        continuation: GoalContinuationData,
        *,
        actor_type: goal_vocabulary.GoalActorType,
        actor_id: str,
        now: Any,
    ) -> tuple[GoalContinuationData, int] | None:
        """Complete a requested continuation and append its closed event; None when it already closed."""
        completed = await GoalStore.mark_continuation_completed(session, continuation_id=continuation.id, now=now)
        if completed is None:
            return None
        return completed, await GoalStore.append_continuation_closed_event(
            session,
            goal=goal,
            continuation=completed,
            previous_status=continuation.status,
            actor_type=actor_type,
            actor_id=actor_id,
            now=now,
        )

    @staticmethod
    async def _cancel_transports_for_closed_continuations(
        continuations: Sequence[GoalContinuationData],
        *,
        reason: str,
        winning_timer_job_id: str | None = None,
    ) -> None:
        if not continuations:
            return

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
