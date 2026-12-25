"""Row-level reads and writes for durable conversation goals.

``GoalService`` owns goal lifecycle rules and transactions; it composes these
statements inside its own session. Every method takes that session and neither
commits nor publishes, so a caller's mutation stays atomic.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from typing import Any
import uuid

import sqlalchemy as sa
from sqlalchemy.engine import RowMapping

from agentflow_core.database.base import (
    ATTENTION_REMINDERS_METADATA_KEY,
    GOAL_MARKER_SOURCE_TYPE,
    ConversationMarkerKind,
)
from agentflow_core.database.goal_vocabulary import (
    GOAL_ACTIVE_CONTINUATION_STATUS_VALUES,
    GOAL_OPEN_STATUS_VALUES,
    GoalActorType,
    GoalContinuationStatus,
    GoalEventType,
    GoalRunStatus,
)
from agentflow_core.database.migration_models import ConversationPart
from agentflow_core.goals.conversation_markers import (
    goal_attention_marker_id,
    goal_attention_marker_kind,
    goal_attention_marker_value,
)
from agentflow_core.goals.errors import GoalNotFoundError, GoalServiceError
from agentflow_core.goals.metadata import (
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
from agentflow_core.goals.models import (
    GOAL_OPEN_STATUSES,
    GoalContinuationData,
    GoalCriterionData,
    GoalCriterionDraft,
    GoalCriterionUpdate,
    GoalEventData,
    GoalEvidence,
    GoalRunData,
    GoalSnapshot,
    merge_json_objects,
)
from agentflow_core.goals.transition_events import GoalTransitionState
from agentflow_core.utils.datetime_utils import as_utc_aware

GOAL_STATE_DIGEST_METADATA_KEY = "goal_state_digest"
_OPEN_STATUS_SQL = "(" + ", ".join(f"'{status}'" for status in GOAL_OPEN_STATUS_VALUES) + ")"
_OPEN_GOAL_WHERE_SQL = f"status IN {_OPEN_STATUS_SQL} AND archived_at IS NULL"
_ACTIVE_CONTINUATION_STATUS_SQL = (
    "(" + ", ".join(f"'{status}'" for status in GOAL_ACTIVE_CONTINUATION_STATUS_VALUES) + ")"
)
_CRITERION_ID_PREFIX = "gcrit"
_EVENT_ID_PREFIX = "gevt"


def goal_transition_part_id_prefix(goal_id: str) -> str:
    """Prefix shared by every transition system-event part id of one goal."""
    return f"goal_transition_{goal_id}_"


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _event_id_for_idempotency(goal_id: str, idempotency_key: str) -> str:
    return f"{_EVENT_ID_PREFIX}_{uuid.uuid5(uuid.NAMESPACE_URL, f'{goal_id}:{idempotency_key}').hex[:16]}"


def _json_dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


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


class GoalStore:
    """Goal, criterion, event, continuation and projection rows, read and written in a caller's session."""

    @staticmethod
    async def fetch_active_continuations(session: Any, goal_id: str) -> tuple[GoalContinuationData, ...]:
        result = await session.execute(
            sa.text(
                f"""
                SELECT *
                FROM goal_continuations
                WHERE goal_id = :goal_id
                  AND status IN {_ACTIVE_CONTINUATION_STATUS_SQL}
                ORDER BY created_at ASC, id ASC
                """  # noqa: S608  # QRY-5[module-constant]: _ACTIVE_CONTINUATION_STATUS_SQL is a module constant of GOAL_ACTIVE_CONTINUATION_STATUS_VALUES
            ),
            {"goal_id": goal_id},
        )
        return tuple(GoalStore.continuation_from_row(row) for row in result.mappings().all())

    @staticmethod
    async def fetch_active_attention_marker_kind(session: Any, goal: GoalRunData) -> str | None:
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
    async def capture_transition_state(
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
        resolved = snapshot if snapshot is not None else await GoalStore.fetch_optional_snapshot(session, goal_id)
        if resolved is None:
            return None
        return GoalTransitionState(
            snapshot=resolved,
            continuations=await GoalStore.fetch_active_continuations(session, goal_id),
            attention_kind=await GoalStore.fetch_active_attention_marker_kind(session, resolved.goal),
        )

    @staticmethod
    async def last_persisted_transition_state_digest(session: Any, goal: GoalRunData) -> tuple[str | None, str | None]:
        row = (
            await session.execute(
                sa.select(ConversationPart.id, ConversationPart.extra_metadata)
                .where(
                    ConversationPart.conversation_id == goal.conversation_id,
                    ConversationPart.part_type == "system_event",
                    ConversationPart.id.startswith(goal_transition_part_id_prefix(goal.id), autoescape=True),
                )
                .order_by(ConversationPart.seq.desc())
                .limit(1)
            )
        ).first()
        if row is None:
            return None, None
        digest = row.extra_metadata.get(GOAL_STATE_DIGEST_METADATA_KEY)
        return row.id, digest if isinstance(digest, str) and digest else None

    @staticmethod
    async def mark_transition_projection(session: Any, goal_id: str, part_id: str) -> None:
        await session.execute(
            sa.text("UPDATE goal_runs SET transition_event_part_id=:part_id WHERE id=:goal_id"),
            {"goal_id": goal_id, "part_id": part_id},
        )

    @staticmethod
    async def insert_criteria(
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
        return [GoalStore.criterion_from_row(row) for row in result.mappings().all()]

    @staticmethod
    async def fetch_goal_for_update(session: Any, goal_id: str) -> GoalRunData:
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
        return GoalStore.goal_from_row(row)

    @staticmethod
    async def fetch_current_open_goal_for_update(session: Any, conversation_id: str) -> GoalRunData:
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
                """  # noqa: S608  # QRY-5[module-constant]: _OPEN_GOAL_WHERE_SQL is a module constant built from GOAL_OPEN_STATUS_VALUES
            ),
            {"conversation_id": conversation_id},
        )
        row = result.mappings().one_or_none()
        if row is None:
            raise GoalNotFoundError(f"Conversation {conversation_id} has no open goal")
        return GoalStore.goal_from_row(row)

    @staticmethod
    async def fetch_latest_unarchived_goal_for_update(session: Any, conversation_id: str) -> GoalRunData:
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
        return GoalStore.goal_from_row(row)

    @staticmethod
    async def fetch_continuation_for_update(session: Any, continuation_id: str) -> GoalContinuationData:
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
        return GoalStore.continuation_from_row(row)

    @staticmethod
    async def fetch_continuation_by_idempotency_key(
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
        return GoalStore.continuation_from_row(row)

    @staticmethod
    async def mark_continuation_completed(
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
                """  # noqa: S608  # QRY-5[module-constant]: _ACTIVE_CONTINUATION_STATUS_SQL is a module constant of GOAL_ACTIVE_CONTINUATION_STATUS_VALUES
            ),
            {"continuation_id": continuation_id, "updated_at": now},
        )
        return GoalStore.continuation_from_row(row) if (row := result.mappings().one_or_none()) is not None else None

    @staticmethod
    async def append_continuation_closed_event(
        session: Any,
        *,
        goal: GoalRunData,
        continuation: GoalContinuationData,
        previous_status: GoalContinuationStatus,
        actor_type: GoalActorType,
        actor_id: str,
        now: Any,
    ) -> int:
        return await GoalStore.append_event(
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
    async def close_continuation(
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
                """  # noqa: S608  # QRY-5[module-constant]: _ACTIVE_CONTINUATION_STATUS_SQL is a module constant of GOAL_ACTIVE_CONTINUATION_STATUS_VALUES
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
        return GoalStore.continuation_from_row(row) if row is not None else None

    @staticmethod
    async def close_open_continuations(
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
                """  # noqa: S608  # QRY-5[module-constant]: _ACTIVE_CONTINUATION_STATUS_SQL is a module constant of GOAL_ACTIVE_CONTINUATION_STATUS_VALUES
            ),
            {
                "goal_id": goal_id,
                "status": status,
                "updated_at": now,
                "mark_cancelled": status == "cancelled",
                "mark_failed": status == "failed",
            },
        )
        return [GoalStore.continuation_from_row(row) for row in result.mappings().all()]

    @staticmethod
    async def fetch_criteria_for_update(session: Any, goal_id: str) -> list[GoalCriterionData]:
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
        return [GoalStore.criterion_from_row(row) for row in result.mappings().all()]

    @staticmethod
    async def apply_criterion_updates(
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
            for criterion in (GoalStore.criterion_from_row(row) for row in result.mappings().all())
        }
        if len(updated_by_id) != len(final_rows_by_id):
            raise GoalServiceError("One or more goal criteria disappeared while applying locked updates")
        return [updated_by_id[update.criterion_id] for update in updates]

    @staticmethod
    async def update_goal_run(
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
        return GoalStore.goal_from_row(row)

    @staticmethod
    async def bump_goal_version_for_criteria_update(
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
        return GoalStore.goal_from_row(result.mappings().one())

    @staticmethod
    async def reopen_goal_run(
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
        return GoalStore.goal_from_row(row)

    @staticmethod
    async def archive_goal_run(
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
        return GoalStore.goal_from_row(row)

    @staticmethod
    async def append_event(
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
    async def has_event_idempotency_key(session: Any, *, goal_id: str, idempotency_key: str) -> bool:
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
    async def fetch_event_by_idempotency_key(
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
        return GoalStore.event_from_row(row)

    @staticmethod
    async def refresh_conversation_goal_summary(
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
                """  # noqa: S608  # QRY-5[module-constant]: only GOAL_METADATA_*_KEY constants from framework.goals.metadata; values bound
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
                """  # noqa: S608  # QRY-5[module-constant]: only GOAL_METADATA_*_KEY constants from framework.goals.metadata; values bound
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
                """  # noqa: S608  # QRY-5[module-constant]: only GOAL_METADATA_*_KEY constants from framework.goals.metadata; values bound
            )
        result = await session.execute(
            statement,
            {
                "conversation_id": conversation_id,
                "goal_id": goal_id,
                "status": status,
                "version": version,
                "event_sequence": event_sequence,
                "updated_at": as_utc_aware(now),
            },
        )
        if getattr(result, "rowcount", None) == 0:
            raise GoalServiceError(f"Conversation {conversation_id} not found while refreshing goal summary {goal_id}")

    @staticmethod
    async def project_goal_attention_marker(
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
                    "updated_at": as_utc_aware(now),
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
                "updated_at": as_utc_aware(now),
            },
        )

    @staticmethod
    async def fetch_snapshot(session: Any, goal_id: str) -> GoalSnapshot:
        snapshot = await GoalStore.fetch_optional_snapshot(session, goal_id)
        if snapshot is None:
            raise GoalNotFoundError(f"Goal {goal_id} not found")
        return snapshot

    @staticmethod
    async def fetch_optional_snapshot(session: Any, goal_id: str) -> GoalSnapshot | None:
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
            goal=GoalStore.goal_from_row(goal_row),
            criteria=[GoalStore.criterion_from_row(row) for row in criteria_result.mappings().all()],
        )

    @staticmethod
    def goal_from_row(row: RowMapping | Mapping[str, Any]) -> GoalRunData:
        return GoalRunData(
            id=str(row["id"]),
            conversation_id=str(row["conversation_id"]),
            objective=str(row["objective"]),
            status=row["status"],
            version=int(row["version"]),
            transition_event_part_id=row.get("transition_event_part_id"),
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
    def criterion_from_row(row: RowMapping | Mapping[str, Any]) -> GoalCriterionData:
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
    def event_from_row(row: RowMapping | Mapping[str, Any]) -> GoalEventData:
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
    def continuation_from_row(row: RowMapping | Mapping[str, Any]) -> GoalContinuationData:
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
