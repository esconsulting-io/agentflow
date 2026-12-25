"""Goal mutations that share the caller's database session and write their history atomically."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa

from agentflow_core.conversations.system_events import write_system_event_in_session
from agentflow_core.database import clock as database_clock, goal_vocabulary
from agentflow_core.database.base import GOAL_MARKER_SOURCE_TYPE
from agentflow_core.goals.conversation_markers import (
    ATTENTION_REMINDER_ACTOR_ID,
    goal_attention_marker_id,
    goal_user_attention_marker_kind,
)
from agentflow_core.goals.conversation_parts import (
    goal_transition_part_id,
)
from agentflow_core.goals.errors import (
    GoalAttentionEpisodeConflictError,
    GoalNotFoundError,
    GoalServiceError,
    GoalVersionConflictError,
)
from agentflow_core.goals.models import (
    GOAL_ACTIVE_STATUSES,
    GoalCheckpoint,
    GoalContinuationCreate,
    GoalContinuationData,
    GoalContinuationRequest,
    GoalEventData,
    GoalRunData,
    goal_status_for_checkpoint,
    validate_completed_checkpoint,
    validate_goal_transition,
)
from agentflow_core.goals.outbound_actions import reject_reserved_goal_autonomy_metadata
from agentflow_core.goals.service_support import (
    GoalCheckpointMutation as _GoalCheckpointMutation,
    GoalContinuationMutation as _GoalContinuationMutation,
    GoalContinuationRequestMutation as _GoalContinuationRequestMutation,
    GoalContinuationRequestRecord,
    canonical_json_dumps,
    continuation_request_transition_event_type,
    criterion_update_payload,
    new_goal_record_id,
    reject_attention_reminder_metadata,
    validate_continuation_actor,
)
from agentflow_core.goals.store import (
    GOAL_STATE_DIGEST_METADATA_KEY,
    GoalStore,
)
from agentflow_core.goals.transition_events import GoalTransitionState, render_goal_transition
from agentflow_core.goals.wake_types import WakeReason, continuation_wake_event_type
from agentflow_core.models.system_events import SystemEventKind
from agentflow_core.utils.datetime_utils import as_utc_aware

_CONTINUATION_ID_PREFIX = "gcont"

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


class GoalSessionWrites:
    """Write goal state and history without opening a second session."""

    @classmethod
    async def _create_continuation_in_session(
        cls, session: Any, payload: GoalContinuationCreate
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
        await cls._write_goal_transition_event(
            session,
            event_type="continuation_started",
            after=after_state,
            event_sequence=event_sequence,
        )
        return _GoalContinuationMutation(continuation, goal, event_sequence)

    @classmethod
    async def record_continuation_request_in_session(
        cls,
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
            return await cls._replay_continuation_request_in_session(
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
            closed = await cls._complete_requested_continuation(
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
        await cls._write_goal_transition_event(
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

    @classmethod
    async def _replay_continuation_request_in_session(
        cls,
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
            closed = await cls._complete_requested_continuation(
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
        await cls._write_goal_transition_event(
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

    @classmethod
    async def _record_checkpoint_in_session(
        cls,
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
        await cls._write_goal_transition_event(
            session, event_type="checkpointed", after=after_state, event_sequence=event_sequence
        )
        return _GoalCheckpointMutation(snapshot, goal, event_sequence, tuple(closed_continuations))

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
