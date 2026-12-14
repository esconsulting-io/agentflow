"""Durable conversation runs, including tenant-wide history and fenced writes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import json
from typing import TYPE_CHECKING, Any, Protocol, cast as typing_cast

from sqlalchemy import Select, desc, exists, func, or_, select, text, tuple_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database._postgresql_helpers import RECOVERABLE_FOREGROUND_STEP_SQL, _escape_like_pattern
from framework.database.base import (
    CONVERSATION_RUN_TERMINAL_STATUSES,
    ConversationRunData,
    ConversationRunStatus,
    GoalBackgroundTurnCountsData,
)
from framework.database.child_notice_receipts import consume_receipts_in_session
from framework.database.conversation_pages import ConversationPagePosition
from framework.database.conversation_stream_notifications import notify_conversation_stream_changed
from framework.database.legacy_offset import with_legacy_offset
from framework.database.migration_models import ConversationPart, ConversationRun, foreground_run_filter
from framework.database.queue_claim import skip_locked_claim
from framework.execution_contract import EXECUTION_REQUEST_PART_TYPES, PENDING_EXECUTION_STATUSES
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import session_scope, write_scope
from framework.utils.json_types import JsonObject

if TYPE_CHECKING:
    from framework.database.postgresql import PostgreSQLDatabase


async def list_all_conversation_runs(
    db: PostgreSQLDatabase,
    *,
    status: str | None = None,
    since: datetime | None = None,
    limit: int = 50,
    after: ConversationPagePosition | None = None,
    legacy_offset: int = 0,
    session: AsyncSession | None = None,
) -> list[ConversationRunData]:
    """List runs across tenant conversations, newest first, after ``after`` (or ``legacy_offset`` rows in)."""
    async with session_scope(db, session) as read_session:
        stmt = select(ConversationRun).order_by(desc(ConversationRun.updated_at), desc(ConversationRun.id))
        stmt = stmt.limit(limit)
        if after is not None:
            stmt = stmt.where(tuple_(ConversationRun.updated_at, ConversationRun.id) < (after.updated_at, after.id))
        if status:
            stmt = stmt.where(ConversationRun.status == status)
        if since is not None:
            stmt = stmt.where(ConversationRun.started_at >= since)
        result = await read_session.execute(with_legacy_offset(stmt, legacy_offset))
        return [conversation_run_to_data(run) for run in result.scalars().all()]


async def count_all_conversation_runs(
    db: PostgreSQLDatabase,
    *,
    status: str | None = None,
    since: datetime | None = None,
    session: AsyncSession | None = None,
) -> int:
    """Count runs across tenant conversations."""
    async with session_scope(db, session) as read_session:
        stmt = select(func.count()).select_from(ConversationRun)
        if status:
            stmt = stmt.where(ConversationRun.status == status)
        if since is not None:
            stmt = stmt.where(ConversationRun.started_at >= since)
        return int((await read_session.execute(stmt)).scalar_one())


def conversation_run_to_data(db_run: ConversationRun) -> ConversationRunData:
    return ConversationRunData(
        id=db_run.id,
        conversation_id=db_run.conversation_id,
        message_id=db_run.message_id,
        root_call_id=db_run.root_call_id,
        user_id=db_run.user_id,
        status=typing_cast(ConversationRunStatus, db_run.status),
        started_at=db_run.started_at,
        updated_at=db_run.updated_at,
        completed_at=db_run.completed_at,
        error_info=db_run.error_info,
        metadata=db_run.extra_metadata,
    )


def conversation_runs_query(
    conversation_id: str,
    *,
    status: str | None = None,
    statuses: Sequence[str] | None = None,
    include_runs_with_active_children: bool = False,
    message_id: str | None = None,
    message_ids: Sequence[str] | None = None,
    origin_type: str | None = None,
    limit: int | None = 50,
    after: ConversationPagePosition | None = None,
) -> Select[tuple[ConversationRun]]:
    stmt = select(ConversationRun).where(ConversationRun.conversation_id == conversation_id)
    if status:
        stmt = stmt.where(ConversationRun.status == status)
    if statuses is not None:
        status_filter = ConversationRun.status.in_(statuses)
        if include_runs_with_active_children:
            status_filter = or_(
                status_filter,
                exists(
                    select(1).where(
                        ConversationPart.conversation_id == ConversationRun.conversation_id,
                        ConversationPart.root_call_id == ConversationRun.root_call_id,
                        ConversationPart.part_type.in_(EXECUTION_REQUEST_PART_TYPES),
                        ConversationPart.status.in_(PENDING_EXECUTION_STATUSES),
                    )
                ),
            )
        stmt = stmt.where(status_filter)
    if message_id is not None:
        stmt = stmt.where(ConversationRun.message_id == message_id)
    if message_ids is not None:
        stmt = stmt.where(ConversationRun.message_id.in_(message_ids))
    if origin_type is not None:
        stmt = stmt.where(ConversationRun.extra_metadata["origin_type"].astext == origin_type)
    if after is not None:
        stmt = stmt.where(tuple_(ConversationRun.updated_at, ConversationRun.id) < (after.updated_at, after.id))
    return stmt.order_by(desc(ConversationRun.updated_at), desc(ConversationRun.id)).limit(limit)


class _SealWriter(Protocol):
    async def __call__(
        self, session: AsyncSession, run_id: str, *, outcome: str, error_info: JsonObject | None
    ) -> tuple[str, JsonObject | None]: ...


@dataclass(frozen=True, slots=True)
class ConversationRunStore:
    """Run persistence. The root-turn service supplies the checks that share the write transaction."""

    db: PostgreSQLDatabase
    fence_admission: Callable[[AsyncSession, str], Awaitable[None]]
    generation_for: Callable[[str], int | None]
    fence_run: Callable[[AsyncSession, str], Awaitable[None]]
    seal_writer: _SealWriter

    async def create_conversation_run(
        self,
        run: ConversationRunData,
        *,
        session: AsyncSession | None = None,
    ) -> ConversationRunData:
        """Create a durable root execution lifecycle row.

        A caller-supplied session owns the commit, and with it the stream wake.
        """
        if session is not None:
            await self.fence_admission(session, run.conversation_id)
            db_run = self._conversation_run_row(run)
            session.add(db_run)
            await session.flush()
            return conversation_run_to_data(db_run)
        try:
            async with write_scope(self.db, None) as owned:
                await self.fence_admission(owned, run.conversation_id)
                db_run = self._conversation_run_row(run)
                owned.add(db_run)
            await notify_conversation_stream_changed(run.conversation_id)
            return conversation_run_to_data(db_run)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to create conversation run {run.id}")
            raise

    def _conversation_run_row(self, run: ConversationRunData) -> ConversationRun:
        return ConversationRun(
            id=run.id,
            conversation_id=run.conversation_id,
            message_id=run.message_id,
            root_call_id=run.root_call_id,
            user_id=run.user_id,
            status=run.status,
            started_at=run.started_at,
            updated_at=run.updated_at,
            completed_at=run.completed_at,
            error_info=run.error_info,
            extra_metadata=run.metadata,
            root_turn_generation=self.generation_for(run.conversation_id),
        )

    async def get_conversation_run(
        self, run_id: str, *, session: AsyncSession | None = None
    ) -> ConversationRunData | None:
        """Get a conversation run by ID."""
        try:
            async with session_scope(self.db, session) as scoped:
                db_run = await scoped.get(ConversationRun, run_id)
                return conversation_run_to_data(db_run) if db_run else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get conversation run {run_id}")
            raise

    async def has_active_foreground_conversation_run(
        self, conversation_id: str, *, session: AsyncSession | None = None
    ) -> bool:
        """Whether a human-requested root run is admitted for this conversation."""
        async with session_scope(self.db, session) as scoped:
            return bool(
                await scoped.scalar(
                    select(exists().where(ConversationRun.conversation_id == conversation_id, foreground_run_filter()))
                )
            )

    async def refresh_conversation_run_activity(
        self, run_id: str, *, session: AsyncSession | None = None
    ) -> ConversationRunData | None:
        """Refresh only an in-flight run; terminal rows are immutable."""
        now = utc_now_aware()
        async with write_scope(self.db, session) as scoped:
            result = await scoped.execute(
                text(
                    """
                    UPDATE conversation_runs
                    SET updated_at = :now
                    WHERE id = :run_id
                      AND status IN ('queued', 'running')
                    RETURNING conversation_id
                    """
                ),
                {"run_id": run_id, "now": now},
            )
            row = result.first()
            if row is None:
                return None
            db_run = await scoped.get(ConversationRun, run_id)
        if session is None:
            await notify_conversation_stream_changed(str(row.conversation_id))
        return conversation_run_to_data(db_run) if db_run else None

    async def finalize_conversation_run_if_open(
        self,
        run_id: str,
        *,
        status: str,
        error_info: JsonObject | None,
        consume_receipt_seqs: frozenset[int] = frozenset(),
        session: AsyncSession | None = None,
    ) -> ConversationRunData | None:
        """Apply the first terminal outcome and reject every delayed finalizer.

        ``consume_receipt_seqs`` commit with the outcome: a finalization that does not land consumes none.
        """
        if status not in CONVERSATION_RUN_TERMINAL_STATUSES:
            raise ValueError(f"Conversation run final status must be terminal: {status!r}")
        now = utc_now_aware()
        async with write_scope(self.db, session) as scoped:
            await self.fence_run(scoped, run_id)
            status, error_info = await self.seal_writer(scoped, run_id, outcome=status, error_info=error_info)
            result = await scoped.execute(
                text(
                    """
                    UPDATE conversation_runs
                    SET status = :status,
                        error_info = CAST(:error_info AS jsonb),
                        completed_at = :now,
                        updated_at = :now
                    WHERE id = :run_id
                      AND status IN ('queued', 'running', 'waiting_for_user')
                    RETURNING conversation_id
                    """
                ),
                {
                    "run_id": run_id,
                    "status": status,
                    "error_info": json.dumps(error_info) if error_info is not None else None,
                    "now": now,
                },
            )
            row = result.first()
            if row is None:  # the run was already terminal, so the seal above wrote nothing
                return None
            if status == "cancelled":
                await scoped.execute(
                    text(
                        """
                        UPDATE conversation_markers
                        SET state = 'resolved', resolved_at = :now, updated_at = :now
                        WHERE conversation_id = :conversation_id
                          AND kind = 'needs_reply'
                          AND state = 'active'
                          AND source_type = 'question_request'
                          AND value ->> 'run_id' = :run_id
                        """
                    ),
                    {"conversation_id": row.conversation_id, "run_id": run_id, "now": now},
                )
            await consume_receipts_in_session(
                scoped,
                conversation_id=str(row.conversation_id),
                seqs=consume_receipt_seqs if status == "completed" else frozenset(),
            )
            db_run = await scoped.get(ConversationRun, run_id, populate_existing=True)
            finalized = conversation_run_to_data(db_run) if db_run else None
        if session is None:
            await notify_conversation_stream_changed(str(row.conversation_id))
        return finalized

    async def fail_orphaned_conversation_run(
        self,
        run_id: str,
        *,
        expected_status: str,
        expected_updated_at: datetime,
        stale_before: datetime,
        error_info: JsonObject,
        session: AsyncSession | None = None,
    ) -> ConversationRunData | None:
        """Fail an in-flight run that no live root-turn owner can still settle.

        A bound run is orphaned once its lease generation was superseded or its
        owner expired; a cleanly released owner has already settled its runs. A
        run without a live owner is also orphaned once the exact revision read
        by the caller stopped heartbeating before ``stale_before``.
        """
        now = utc_now_aware()
        async with write_scope(self.db, session) as scoped:
            result = await scoped.execute(
                text(
                    f"""
                    UPDATE conversation_runs AS run
                    SET status = 'failed',
                        error_info = CAST(:error_info AS jsonb),
                        extra_metadata = COALESCE(run.extra_metadata, '{{}}'::jsonb)
                            || '{{"orphan_recovered": true}}'::jsonb,
                        completed_at = :now,
                        updated_at = :now
                    WHERE run.id = :run_id
                      AND run.status IN ('queued', 'running')
                      AND NOT ({RECOVERABLE_FOREGROUND_STEP_SQL})
                      AND (
                        EXISTS (
                            SELECT 1 FROM conversation_root_turn_leases lease
                            WHERE lease.conversation_id = run.conversation_id
                              AND run.root_turn_generation IS NOT NULL
                              AND (
                                lease.generation > run.root_turn_generation
                                OR (
                                    lease.generation = run.root_turn_generation
                                    AND lease.owner_id IS NOT NULL
                                    AND lease.expires_at <= clock_timestamp()
                                )
                              )
                        )
                        OR (
                            run.status = :expected_status
                            AND run.updated_at = :expected_updated_at
                            AND run.updated_at < :stale_before
                            AND NOT EXISTS (
                                SELECT 1 FROM conversation_root_turn_leases lease
                                WHERE lease.conversation_id = run.conversation_id
                                  AND lease.generation = run.root_turn_generation
                                  AND lease.owner_id IS NOT NULL
                                  AND lease.expires_at > clock_timestamp()
                            )
                        )
                      )
                    RETURNING run.conversation_id
                    """  # noqa: S608  # QRY-5[module-constant]: RECOVERABLE_FOREGROUND_STEP_SQL module constant
                ),
                {
                    "run_id": run_id,
                    "expected_status": expected_status,
                    "expected_updated_at": expected_updated_at,
                    "stale_before": stale_before,
                    "error_info": json.dumps(error_info),
                    "now": now,
                },
            )
            row = result.first()
            if row is None:
                return None
            db_run = await scoped.get(ConversationRun, run_id)
        if session is None:
            await notify_conversation_stream_changed(str(row.conversation_id))
        return conversation_run_to_data(db_run) if db_run else None

    async def fail_orphaned_conversation_runs(
        self,
        *,
        stale_before: datetime,
        error_info: JsonObject,
        limit: int,
        session: AsyncSession | None = None,
    ) -> list[str]:
        """Fail every orphaned in-flight run whose last liveness stamp predates *stale_before*.

        Same orphan predicate as ``fail_orphaned_conversation_run``'s heartbeat branch: the run stopped stamping
        and no live root-turn owner holds its generation. One statement regardless of how many rows match, so sweep
        cost stays flat as run volume grows. Returns the distinct conversation ids that changed so the caller can
        wake their streams; that list is empty on a healthy deployment, which is the normal case.
        """
        async with write_scope(self.db, session) as session:
            result = await session.execute(
                skip_locked_claim(
                    f"""
                    UPDATE conversation_runs AS run
                    SET status = 'failed',
                        error_info = CAST(:error_info AS jsonb),
                        extra_metadata = COALESCE(run.extra_metadata, '{{}}'::jsonb)
                            || '{{"orphan_recovered": true}}'::jsonb,
                        completed_at = :now,
                        updated_at = :now
                    WHERE run.id IN (
                        SELECT run.id
                        FROM conversation_runs AS run
                        WHERE run.status IN ('queued', 'running')
                          AND NOT ({RECOVERABLE_FOREGROUND_STEP_SQL})
                          AND run.updated_at < :stale_before
                          AND NOT EXISTS (
                              SELECT 1 FROM conversation_root_turn_leases lease
                              WHERE lease.conversation_id = run.conversation_id
                                AND lease.generation = run.root_turn_generation
                                AND lease.owner_id IS NOT NULL
                                AND lease.expires_at > clock_timestamp()
                          )
                        ORDER BY run.updated_at
                        LIMIT :limit
                        FOR UPDATE OF run SKIP LOCKED
                    )
                    RETURNING run.conversation_id
                    """  # noqa: S608  # QRY-5[module-constant]: RECOVERABLE_FOREGROUND_STEP_SQL module constant
                ),
                {
                    "stale_before": stale_before,
                    "now": utc_now_aware(),
                    "error_info": json.dumps(error_info),
                    "limit": limit,
                },
            )
            rows = result.fetchall()
            if not rows:
                return []
        return list(dict.fromkeys(str(row.conversation_id) for row in rows))

    async def update_conversation_run_guardrail_evaluation_if_status(
        self,
        run_id: str,
        *,
        evaluation_key: str,
        expected_status: str,
        evaluation_updates: Mapping[str, object],
        expected_record: Mapping[str, object] | None = None,
        session: AsyncSession | None = None,
    ) -> ConversationRunData | None:
        """Merge ``evaluation_updates`` into ``guardrails.evaluations[evaluation_key]`` when its status matches.

        The row lock makes stale settlement recovery a compare-and-set against
        the same durable row updated by the live guardrail worker. Whichever
        transition commits second observes the first instead of clobbering it.
        ``expected_record`` additionally requires the whole record to be unchanged
        since the caller read it. With ``session`` the write joins the caller's
        transaction, which commits it and notifies the conversation stream.
        """
        try:
            async with session_scope(self.db, session) as scoped_session:
                await self.fence_run(scoped_session, run_id)
                result = await scoped_session.execute(
                    select(ConversationRun).where(ConversationRun.id == run_id).with_for_update()
                )
                db_run = result.scalar_one_or_none()
                if db_run is None:
                    return None

                metadata = dict(typing_cast(dict[str, Any], db_run.extra_metadata))
                guardrails = metadata.get("guardrails")
                if not isinstance(guardrails, dict):
                    return None
                evaluations = guardrails.get("evaluations")
                if not isinstance(evaluations, dict):
                    return None
                evaluation = evaluations.get(evaluation_key)
                if not isinstance(evaluation, dict) or evaluation.get("status") != expected_status:
                    return None
                if expected_record is not None and evaluation != expected_record:
                    return None

                metadata["guardrails"] = {
                    **guardrails,
                    "evaluations": {**evaluations, evaluation_key: {**evaluation, **evaluation_updates}},
                }
                db_run.extra_metadata = typing_cast(Any, metadata)
                db_run.updated_at = typing_cast(Any, utc_now_aware())
                await scoped_session.flush()
                if session is None:
                    await scoped_session.commit()
                updated = conversation_run_to_data(db_run)

            if session is None:
                await notify_conversation_stream_changed(updated.conversation_id)
            return updated
        except SQLAlchemyError as e:
            e.add_note(f"Failed to compare-and-set guardrail evaluation for run {run_id}")
            raise

    async def record_conversation_run_guardrail_evaluation(
        self,
        run_id: str,
        evaluation_key: str,
        payload: JsonObject,
        *,
        session: AsyncSession | None = None,
    ) -> None:
        """Atomically record one keyed guardrail outcome."""
        try:
            async with write_scope(self.db, session) as scoped:
                await self.fence_run(scoped, run_id)
                result = await scoped.execute(
                    text(
                        """
                        UPDATE conversation_runs
                        SET extra_metadata = (
                            COALESCE(extra_metadata, '{}'::jsonb)
                            || jsonb_build_object(
                                'guardrails',
                                COALESCE(extra_metadata -> 'guardrails', '{}'::jsonb)
                                    || jsonb_build_object(
                                        'evaluations',
                                    COALESCE(
                                        extra_metadata #> '{guardrails,evaluations}',
                                        '{}'::jsonb
                                    )
                                    || jsonb_build_object(
                                        CAST(:evaluation_key AS text),
                                        CAST(:payload AS jsonb)
                                    )
                                )
                            )
                        ),
                        updated_at = :updated_at
                        WHERE id = :run_id
                        RETURNING conversation_id
                        """
                    ),
                    {
                        "run_id": run_id,
                        "evaluation_key": evaluation_key,
                        "payload": json.dumps(payload),
                        "updated_at": utc_now_aware(),
                    },
                )
                conversation_id = result.scalar_one_or_none()
            if conversation_id is not None and session is None:
                await notify_conversation_stream_changed(conversation_id)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to record guardrail evaluation for run {run_id}")
            raise

    async def list_conversation_runs(
        self,
        conversation_id: str,
        *,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        include_runs_with_active_children: bool = False,
        message_id: str | None = None,
        message_ids: Sequence[str] | None = None,
        origin_type: str | None = None,
        limit: int | None = 50,
        after: ConversationPagePosition | None = None,
        legacy_offset: int = 0,
        session: AsyncSession | None = None,
    ) -> list[ConversationRunData]:
        """List runs for a conversation, newest first."""
        try:
            statuses_tuple = tuple(statuses) if statuses is not None else None
            message_ids_tuple = tuple(message_ids) if message_ids is not None else None
            if statuses_tuple == ():
                return []
            if message_ids_tuple == ():
                return []
            async with session_scope(self.db, session) as scoped:
                stmt = conversation_runs_query(
                    conversation_id,
                    status=status,
                    statuses=statuses_tuple,
                    include_runs_with_active_children=include_runs_with_active_children,
                    message_id=message_id,
                    message_ids=message_ids_tuple,
                    origin_type=origin_type,
                    limit=limit,
                    after=after,
                )
                result = await scoped.execute(with_legacy_offset(stmt, legacy_offset))
                return [conversation_run_to_data(run) for run in result.scalars().all()]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list conversation runs for {conversation_id}")
            raise

    async def get_conversation_run_by_root_call_id(
        self, root_call_id: str, *, session: AsyncSession | None = None
    ) -> ConversationRunData | None:
        """Lookup a conversation run by its ``root_call_id``."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = (
                    select(ConversationRun)
                    .where(ConversationRun.root_call_id == root_call_id)
                    .order_by(desc(ConversationRun.started_at))
                    .limit(1)
                )
                result = await scoped.execute(stmt)
                db_run = result.scalar_one_or_none()
                return conversation_run_to_data(db_run) if db_run else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get conversation run for root_call_id {root_call_id}")
            raise

    async def count_conversation_runs(
        self,
        conversation_id: str,
        *,
        status: str | None = None,
        session: AsyncSession | None = None,
    ) -> int:
        """Count runs matching the same filters as ``list_conversation_runs``.

        Used by the API layer to populate ``total`` in paginated responses
        without paying for a full row read.
        """
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = (
                    select(func.count())
                    .select_from(ConversationRun)
                    .where(ConversationRun.conversation_id == conversation_id)
                )
                if status:
                    stmt = stmt.where(ConversationRun.status == status)
                return int((await scoped.execute(stmt)).scalar_one())
        except SQLAlchemyError as e:
            e.add_note(f"Failed to count conversation runs for {conversation_id}")
            raise

    async def count_goal_background_turns(
        self,
        conversation_id: str,
        *,
        since: datetime,
        exclude_root_call_id: str,
        exclude_seed_part_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> GoalBackgroundTurnCountsData:
        """Count prior hidden goal runs for both budget windows in one query."""
        goal_root_call = or_(
            ConversationRun.root_call_id.like(f"{_escape_like_pattern('goal_start_')}%", escape="\\"),
            ConversationRun.root_call_id.like(f"{_escape_like_pattern('goal_progress_')}%", escape="\\"),
            ConversationRun.root_call_id.like(f"{_escape_like_pattern('goal_wake_')}%", escape="\\"),
        )
        logical_turn = func.coalesce(ConversationRun.message_id, ConversationRun.root_call_id)
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = (
                    select(
                        func.count(func.distinct(logical_turn))
                        .filter(ConversationRun.started_at >= since)
                        .label("daily_count"),
                        func.count(func.distinct(logical_turn)).label("total_count"),
                    )
                    .select_from(ConversationRun)
                    .where(
                        ConversationRun.conversation_id == conversation_id,
                        goal_root_call,
                        ConversationRun.root_call_id != exclude_root_call_id,
                    )
                )
                if exclude_seed_part_id is not None:
                    stmt = stmt.where(ConversationRun.message_id.is_distinct_from(exclude_seed_part_id))
                row = (await scoped.execute(stmt)).one()
                return GoalBackgroundTurnCountsData(
                    daily_count=int(row.daily_count),
                    total_count=int(row.total_count),
                )
        except SQLAlchemyError as e:
            e.add_note(f"Failed to count goal background turns (conversation_id={conversation_id})")
            raise
