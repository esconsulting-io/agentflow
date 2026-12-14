"""Persist conversation parts under the active writer and timeline guards."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import select, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.batch import subtree_cancellation
from framework.database._conversation_parts_mixin import _fence_root_turn
from framework.database._execution_completion import new_execution_response_row, stamp_completion_timing
from framework.database._postgresql_helpers import _attachment_link_conflicts, _escape_like_pattern
from framework.database.base import (
    COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR,
    AttachmentLinkingError,
    ConversationPartData,
    ConversationTruncationBlocked,
    compare_variant_group,
    is_user_visible_part,
)
from framework.database.connection import resolved_tenant_name
from framework.database.conversation_stream_notifications import (
    notify_conversation_stream_changed,
    notify_conversation_streams_changed,
)
from framework.database.migration_models import (
    Attachment,
    ConversationPart,
)
from framework.execution.root_turn_authority import current_root_turn, fence_root_turn_transaction
from framework.execution.runtime_partition import current_runtime_scope_partition
from framework.execution_contract import (
    is_execution_request_part_type,
    is_terminal_status,
)
from framework.logging.enhanced_logger import get_logger
from framework.observability.trace_payloads import (
    TracePhasePayloadWrite,
)
from framework.services import response_write_fences
from framework.services.access_control_service import require_conversation_access
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from framework.database.postgresql import PostgreSQLDatabase
    from framework.services.response_write_fences import SelectedResponseWriter

logger = get_logger()


@dataclass(frozen=True, slots=True)
class ConversationPartStore:
    db: PostgreSQLDatabase

    async def reserve_conversation_part_seq_block(
        self,
        conversation_id: str,
        block_size: int,
        *,
        session: AsyncSession | None = None,
    ) -> int:
        """Atomically reserve a contiguous seq block for a conversation."""
        self.db._validate_conversation_part_seq_block_size(block_size)

        try:
            if session is not None:  # joined: the caller's transaction need not be open yet
                return await self.db._reserve_conversation_part_seq_block_in_session(
                    session, conversation_id=conversation_id, block_size=block_size
                )
            async with write_scope(self.db, None) as owned:
                return await self.db._reserve_conversation_part_seq_block_in_session(
                    owned, conversation_id=conversation_id, block_size=block_size
                )
        except SQLAlchemyError as e:
            e.add_note(f"Failed to reserve seq block for conversation {conversation_id}")
            raise

    async def repair_conversation_part_seq_counter(
        self, conversation_id: str, *, session: AsyncSession | None = None
    ) -> int:
        """Advance a conversation's seq counter past the persisted high-water mark."""
        stmt = text(
            """
            UPDATE conversations
            SET next_conversation_part_seq = GREATEST(
                next_conversation_part_seq,
                (
                    SELECT COALESCE(MAX(seq), -1) + 1
                    FROM conversation_parts
                    WHERE conversation_id = :conversation_id
                )
            )
            WHERE id = :conversation_id
            RETURNING next_conversation_part_seq
            """
        )

        try:
            async with write_scope(self.db, session) as session:
                result = await session.execute(stmt, {"conversation_id": conversation_id})
                row = result.first()
                if row is None:
                    raise ValueError(f"Conversation not found: {conversation_id}")
                return int(row.next_conversation_part_seq)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to repair seq counter for conversation {conversation_id}")
            raise

    async def upsert_trace_phase_payloads(
        self,
        payloads: Sequence[TracePhasePayloadWrite],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        """Persist compressed trace-phase payloads.

        When ``session`` is supplied, the caller owns the transaction and must
        commit or roll back the surrounding unit of work. Without a supplied
        session this method opens its own session and commits before returning.
        """
        if not payloads:
            return

        if session is not None:
            await self.db._upsert_trace_phase_payloads_in_session(session, payloads)
            return

        try:
            async with write_scope(self.db, None) as own_session:
                changed = await self.db._upsert_trace_phase_payloads_in_session(own_session, payloads)
                conversations = (
                    list(
                        (
                            await own_session.scalars(
                                select(ConversationPart.conversation_id)
                                .where(ConversationPart.id.in_(changed))
                                .distinct()
                            )
                        ).all()
                    )
                    if changed
                    else []
                )
            if conversations:
                await notify_conversation_streams_changed(conversations)
        except SQLAlchemyError as exc:
            exc.add_note("Failed to persist compressed trace phase payloads")
            raise

    async def _create_conversation_part_in_session(
        self,
        session: AsyncSession,
        part: ConversationPartData,
        *,
        commit: bool,
    ) -> ConversationPartData:

        await response_write_fences.fence_part_writer_in_session(session, part)
        return await self.db._insert_conversation_part_in_session(session, part, commit=commit)

    async def create_conversation_part(
        self,
        part: ConversationPartData,
        *,
        session: AsyncSession | None = None,
    ) -> ConversationPartData:
        """Create a new conversation part record.

        Also bumps the parent conversation's ``updated_at`` so the sidebar's
        most-recently-active sort sees new-message activity (a pure INSERT on
        ``conversation_parts`` would leave the parent's ``onupdate=now()``
        untouched). ``last_message_at`` is bumped only when the part is
        user-visible (see ``is_user_visible_part``) so the SPA's unread-dot
        comparison ignores tool/system/sub-agent churn.

        When this owns the session, the stream wake fires after the session
        context exits: the notification still follows the commit, but it no
        longer holds one of the few pooled DB connections across Redis I/O —
        which a streamed response does roughly 25 times per response. A
        caller-supplied session owns its own commit, and with it its own
        notification.
        """
        try:
            if session is not None:
                return await self._create_conversation_part_in_session(session, part, commit=False)
            async with session_scope(self.db, None) as owned_session:
                created = await self._create_conversation_part_in_session(owned_session, part, commit=True)
            await notify_conversation_stream_changed(part.conversation_id)
            return created
        except IntegrityError as e:
            # PK collisions (outbox idempotent retry) and FK violations
            # (missing conversation) are both absorbed by the upstream
            # outbox handler so the row DELETEs cleanly. DEBUG, not ERROR
            # — a per-row stack trace flooded logs whenever a crashed
            # stream left behind dead outbox rows.
            logger.debug(f"Integrity error creating conversation part {part.id}: {type(e).__name__}")
            raise
        except SQLAlchemyError as e:
            e.add_note(f"Failed to create conversation part {part.id}")
            raise

    async def create_conversation_part_with_attachments(
        self,
        part: ConversationPartData,
        attachment_ids: Sequence[str],
        *,
        session: AsyncSession | None = None,
    ) -> ConversationPartData:
        """Create a conversation part and link uploaded attachments atomically.

        A caller-supplied session owns the commit, and with it the stream wake.
        """
        try:
            async with write_scope(self.db, session) as scoped:
                await _fence_root_turn(scoped, part.conversation_id)
                result = await scoped.execute(
                    select(Attachment).where(Attachment.id.in_(attachment_ids)).with_for_update()
                )
                attachments_by_id = {attachment.id: attachment for attachment in result.scalars().all()}
                unlinked_ids: list[str] = []
                already_linked_ids: list[str] = []
                for attachment_id in attachment_ids:
                    attachment = attachments_by_id.get(attachment_id)
                    if attachment is None:
                        unlinked_ids.append(attachment_id)
                    elif _attachment_link_conflicts(
                        attachment,
                        part_id=part.id,
                        conversation_id=part.conversation_id,
                    ):
                        unlinked_ids.append(attachment_id)
                        already_linked_ids.append(attachment_id)

                if unlinked_ids:
                    raise AttachmentLinkingError(
                        unlinked_ids,
                        already_linked_ids=already_linked_ids,
                    )

                db_part = self.db._conversation_part_model_from_data(part)
                scoped.add(db_part)
                await self.db._bump_conversation_activity_for_part(scoped, part)
                # The attachment FK targets this row; flush before mutating attachments
                # so SQLAlchemy cannot emit attachment UPDATEs before the part INSERT.
                await scoped.flush()

                for attachment_id in attachment_ids:
                    attachment = attachments_by_id[attachment_id]
                    attachment.part_id = part.id
                    if attachment.conversation_id is None:
                        attachment.conversation_id = part.conversation_id

                created = self.db._conversation_part_to_data(db_part)
            # Post-commit, and outside the session, so the pooled connection is
            # already back in the pool before the Redis wake goes out.
            if session is None:
                await notify_conversation_stream_changed(part.conversation_id)
            return created
        except IntegrityError as e:
            logger.debug(f"Integrity error creating conversation part {part.id} with attachments: {type(e).__name__}")
            raise
        except AttachmentLinkingError:
            raise
        except SQLAlchemyError as e:
            e.add_note(f"Failed to create conversation part {part.id} with attachments")
            raise

    async def update_conversation_part(
        self,
        part_id: str,
        updates: Mapping[str, object],
        *,
        bump_conversation_activity: bool = False,
        bump_replay_version: bool = True,
        bump_structural_version: bool = True,
        session: AsyncSession | None = None,
    ) -> ConversationPartData | None:
        """Update an existing conversation part record.

        ``bump_conversation_activity`` refreshes the parent conversation's
        activity/replay metadata. For visible root messages this also bumps
        ``last_message_at`` for unread calculations.

        ``bump_structural_version`` controls whether replay-version activity
        invalidates the structural history snapshot. A caller may suppress
        that invalidation for bookkeeping-only updates; a changed canonical
        replay field still invalidates the snapshot.
        """

        async def _update(active_session: AsyncSession, *, commit: bool) -> ConversationPartData | None:
            db_part = await active_session.get(ConversationPart, part_id)
            if not db_part:
                logger.debug(f"Conversation part {part_id} not found")
                return None

            # User feedback annotates saved output; its caller owns editor authorization.
            if not updates or not updates.keys() <= {"feedback", "feedback_updated_at"}:
                await response_write_fences.fence_part_writer_in_session(active_session, db_part)
            await active_session.execute(
                text("SELECT id FROM conversations WHERE id = :conversation_id FOR UPDATE"),
                {"conversation_id": db_part.conversation_id},
            )

            canonical_replay_change = self.db._apply_part_updates(db_part, updates)

            if updates.get("status") in ["completed", "failed", "cancelled"] and db_part.completed_at is None:
                db_part.completed_at = utc_now_aware()
            structural_bump = bump_structural_version or canonical_replay_change
            if bump_conversation_activity:
                # Visibility is computed against the POST-setattr ORM
                # state, so this answers "does the part look visible
                # AFTER this write?" — the semantics are: a write that
                # makes a part newly visible bumps ``last_message_at``;
                # a write that retroactively hides an already-bumped
                # part (e.g. moderation flips ``ui_hidden=True``) does
                # NOT roll the column back. ``last_message_at`` answers
                # "was there ever visible activity?", not "is the
                # latest activity visible right now?" — a roll-back
                # would also race with concurrent visible writes.
                is_visible = is_user_visible_part(
                    db_part.part_type,
                    parent_call_id=db_part.parent_call_id,
                    extra_metadata=db_part.extra_metadata,
                )
                # GREATEST + COALESCE-to-epoch keeps both timestamps
                # monotonic under concurrent commits — see the same
                # pattern in ``create_conversation_part``.
                replay_clause = ""
                if bump_replay_version:
                    replay_clause = ", replay_version = replay_version + 1"
                    if structural_bump:
                        replay_clause += ", structural_version = structural_version + 1"
                elif structural_bump:
                    replay_clause = ", structural_version = structural_version + 1"
                await active_session.execute(
                    text(
                        "UPDATE conversations "  # noqa: S608  # QRY-5[literal-fragment]: replay_clause is built from literal replay/structural_version bumps; values are binds
                        "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamptz), :now), "
                        "    last_message_at = CASE "
                        "        WHEN :is_visible "
                        "        THEN GREATEST(COALESCE(last_message_at, 'epoch'::timestamptz), :now) "
                        "        ELSE last_message_at "
                        f"    END{replay_clause} "
                        "WHERE id = :conversation_id"
                    ),
                    {
                        "now": utc_now_aware(),
                        "is_visible": is_visible,
                        "conversation_id": db_part.conversation_id,
                    },
                )
            elif bump_replay_version:
                structural_clause = ", structural_version = structural_version + 1" if structural_bump else ""
                await active_session.execute(
                    text(
                        "UPDATE conversations "  # noqa: S608  # QRY-5[literal-fragment]: structural_clause is '' or the literal structural_version bump
                        "SET replay_version = replay_version + 1 "
                        f"{structural_clause} "
                        "WHERE id = :conversation_id"
                    ),
                    {"conversation_id": db_part.conversation_id},
                )
            elif structural_bump:
                await active_session.execute(
                    text(
                        "UPDATE conversations "
                        "SET structural_version = structural_version + 1 "
                        "WHERE id = :conversation_id"
                    ),
                    {"conversation_id": db_part.conversation_id},
                )

            if commit:
                await active_session.commit()
            else:
                await active_session.flush()
            return self.db._conversation_part_to_data(db_part)

        try:
            if session is not None:
                return await _update(session, commit=False)
            async with session_scope(self.db, None) as owned_session:
                updated = await _update(owned_session, commit=True)
            # Post-commit, and outside the session, so the pooled connection is
            # already back in the pool before the Redis wake goes out.
            if updated is not None:
                await notify_conversation_stream_changed(updated.conversation_id)
            return updated
        except SQLAlchemyError as e:
            e.add_note(f"Failed to update conversation part {part_id}")
            raise

    async def complete_execution_part_atomic(
        self,
        *,
        request_part_id: str,
        response_part_id: str,
        request_updates: Mapping[str, object],
        response_updates: Mapping[str, object],
        session: AsyncSession | None = None,
    ) -> ConversationPartData | None:
        """Apply request UPDATE + response UPSERT in a single transaction.

        Wrapping the request UPDATE and the response INSERT/UPDATE in one
        session makes completion all-or-nothing: a connection drop between
        the two operations can't leave the request marked ``completed``
        with no matching response.

        When this owns the session, the stream wake fires after the session
        context exits — same ordering contract as ``create_conversation_part``
        and ``update_conversation_part``. A caller-supplied session owns its
        own commit, and with it its own notification.
        """

        async def _complete(active_session: AsyncSession, *, commit: bool) -> ConversationPartData | None:
            conversation_id_result = await active_session.execute(
                select(ConversationPart).where(ConversationPart.id == request_part_id)
            )
            request_hint = conversation_id_result.scalar_one_or_none()
            if request_hint is None:
                return None
            request_conversation_id = request_hint.conversation_id

            await response_write_fences.fence_execution_completion_in_session(
                active_session, request_hint, response_part_id, request_updates, response_updates
            )
            await active_session.execute(
                text("SELECT id FROM conversations WHERE id = :conversation_id FOR UPDATE"),
                {"conversation_id": request_conversation_id},
            )
            request_row = await active_session.get(ConversationPart, request_part_id, with_for_update=True)
            if request_row is None:
                return None
            if not is_execution_request_part_type(request_row.part_type):
                raise ValueError(
                    f"Execution completion requires a request row, got part_type={request_row.part_type!r}"
                )
            if is_terminal_status(request_row.status):
                response_row = await active_session.get(ConversationPart, response_part_id)
                return self.db._conversation_part_to_data(response_row) if response_row is not None else None

            request_values = dict(request_updates)
            response_values = dict(response_updates)

            completed_at = stamp_completion_timing(request_values, response_values, request_row.started_at)

            response_row = await active_session.get(ConversationPart, response_part_id)
            if "seq" in response_values:
                self.db._conversation_part_update_value("seq", response_values["seq"])
                response_seq = response_values["seq"]
            else:
                response_seq = None
            if response_row is None and response_seq is None:
                response_seq = await self.db._reserve_conversation_part_seq_block_in_session(
                    active_session,
                    conversation_id=request_row.conversation_id,
                    block_size=1,
                )
                response_values["seq"] = response_seq

            canonical_replay_change = self.db._apply_part_updates(request_row, request_values)
            terminal_status = request_values.get("status") in ("completed", "failed", "cancelled")
            if terminal_status and request_row.completed_at is None:
                request_row.completed_at = completed_at

            response_terminal_status = response_values.get("status") in (
                "completed",
                "failed",
                "cancelled",
            )
            response_row_created = response_row is None
            if response_row is not None:
                canonical_replay_change = (
                    self.db._apply_part_updates(response_row, response_values) or canonical_replay_change
                )
                if request_row.replaced_at is not None and response_row.replaced_at is None:
                    response_row.replaced_at = request_row.replaced_at
                    canonical_replay_change = True
                if response_terminal_status and response_row.completed_at is None:
                    response_row.completed_at = completed_at
            else:
                response_row = new_execution_response_row(
                    request_row,
                    response_part_id=response_part_id,
                    response_seq=response_seq,
                    status=response_values.get("status"),
                    completed_at=completed_at,
                )
                self.db._apply_part_updates(response_row, response_values)
                if response_terminal_status and response_row.completed_at is None:
                    response_row.completed_at = completed_at
                active_session.add(response_row)

            # Bump parent conversation's ``updated_at`` so the sidebar
            # sort + change detection see the tool completion. Tool /
            # sub-agent responses are never user-visible, so
            # ``last_message_at`` is intentionally left alone — that
            # column drives the SPA's unread blue-dot.
            history_cursor_clauses = [
                "replay_version = replay_version + 1",
            ]
            if response_row_created:
                history_cursor_clauses.append("append_seq = append_seq + 1")
            if canonical_replay_change:
                history_cursor_clauses.append("structural_version = structural_version + 1")
            await active_session.execute(
                text(
                    "UPDATE conversations "  # noqa: S608  # QRY-5[literal-fragment]: history_cursor_clauses holds only literal version-bump clauses; values are binds
                    "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamptz), :now), "
                    f"    {', '.join(history_cursor_clauses)} "
                    "WHERE id = :conversation_id"
                ),
                {"now": utc_now_aware(), "conversation_id": request_row.conversation_id},
            )

            if commit:
                await active_session.commit()
            else:
                await active_session.flush()
            return self.db._conversation_part_to_data(response_row)

        try:
            if session is not None:
                return await _complete(session, commit=False)
            async with session_scope(self.db, None) as owned_session:
                completed = await _complete(owned_session, commit=True)
            # Post-commit, and outside the session, so the pooled connection is
            # already back in the pool before the Redis wake goes out.
            if completed is not None:
                await notify_conversation_stream_changed(completed.conversation_id)
            return completed
        except SQLAlchemyError as e:
            e.add_note(
                f"Failed to atomically complete execution part request={request_part_id} response={response_part_id}"
            )
            raise

    async def mark_conversation_parts_replaced(
        self,
        conversation_id: str,
        from_seq: int,
        *,
        preserve_part_id: str | None = None,
        clear_metadata_keys: Sequence[str] = (),
        session: AsyncSession | None = None,
    ) -> list[tuple[str, str | None]]:
        """Mark active parts at or above ``from_seq`` as replaced.

        Returns ``(part_id, call_id)`` for each part this call flipped to
        ``replaced_at`` (an empty list when nothing matched); ``call_id`` is
        ``None`` for parts that carry no agent call (e.g. user messages). The
        caller needs BOTH: artifacts are stamped with either the producing
        ``call_id`` (streamed/tool artifacts) or the replaced part's own row id
        (internal-tool artifacts keyed by the user-message part id), so it drives
        any artifacts those parts produced to a terminal status — and a
        regenerated turn never leaves live artifact rows detached from an active
        text part.

        Takes a row-level ``SELECT ... FOR UPDATE`` on the conversations
        row before the cascade UPDATE so concurrent regenerates serialize
        at the conversation level (not just at the per-(conversation,
        message) request lock the API layer applies) and any in-flight
        prior-turn part inserts queue behind us. Once we commit, those
        inserts proceed and are caught by the cascade if their seq is at
        or above ``from_seq`` — their own ``replaced_at IS NULL`` guard
        sees the now-committed UPDATE in their snapshot.

        Bumps the parent conversation's ``replay_version`` so streaming
        subscribers see a probe change even when no new parts have been
        written yet. Optionally strips JSONB metadata keys (e.g. scoped
        memory checkpoints) atomically with the cascade so a regenerate that
        fails before its assistant turn lands leaves no state pointing at the
        replaced turn.
        """
        now = utc_now_aware()
        try:
            replaced_parts: list[tuple[str, str | None]] = []
            async with write_scope(self.db, session) as scoped:
                roots = list(
                    (
                        await scoped.execute(
                            select(ConversationPart.root_call_id)
                            .where(
                                ConversationPart.conversation_id == conversation_id,
                                ConversationPart.seq >= from_seq,
                                ConversationPart.root_call_id.is_not(None),
                                # The admitted replacement prompt already carries the new writer's root.
                                ConversationPart.id.is_distinct_from(preserve_part_id),
                                ConversationPart.replaced_at.is_(None),
                            )
                            .distinct()
                        )
                    ).scalars()
                )

                lease = current_root_turn()
                if lease is not None:
                    lease.check()
                    if lease.authority.conversation_id != conversation_id:
                        raise ValueError("Truncation belongs to a different root turn")
                    await fence_root_turn_transaction(scoped, lease.authority)
                run_ids = list(
                    (
                        await scoped.execute(
                            text("""
                    SELECT r.id FROM conversation_runs r
                    JOIN conversation_parts u ON u.id=r.message_id AND u.conversation_id=r.conversation_id
                    WHERE r.conversation_id=:conversation_id AND u.part_type='user'
                      AND (u.seq>=:from_seq OR u.id=:preserve_part_id)
                      AND r.id IS DISTINCT FROM CAST(:current_run_id AS text)
                """),
                            {
                                "conversation_id": conversation_id,
                                "from_seq": from_seq,
                                "preserve_part_id": preserve_part_id,
                                "current_run_id": lease.run_id if lease is not None else None,
                            },
                        )
                    ).scalars()
                )
                await response_write_fences.revoke_response_writers_in_session(
                    scoped,
                    conversation_id,
                    root_call_ids=cast(list[str], roots),  # SQL excludes null root IDs.
                    run_ids=run_ids,
                )
                # Lock the conversations row after the exact retiring scopes.
                # AND in-flight part inserts on this conversation serialize
                # against the cascade.
                await scoped.execute(
                    text("SELECT id FROM conversations WHERE id = :conversation_id FOR UPDATE"),
                    {"conversation_id": conversation_id},
                )
                unsettled = await scoped.scalar(
                    text("""
                    SELECT EXISTS (SELECT 1 FROM conversation_parts
                    WHERE conversation_id=:conversation_id AND seq>=:from_seq
                      AND part_type IN ('tool_request','sub_agent_request')
                      AND status IN ('queued','running')
                      AND id IS DISTINCT FROM CAST(:preserve_part_id AS varchar))
                """),
                    {"conversation_id": conversation_id, "from_seq": from_seq, "preserve_part_id": preserve_part_id},
                )
                if unsettled:
                    raise ConversationTruncationBlocked(
                        "An execution in this turn has not settled; "
                        "wait for cancellation or reconcile it before retrying"
                    )
                result = await scoped.execute(
                    text(
                        """
                        UPDATE conversation_parts
                           SET replaced_at = :now
                         WHERE conversation_id = :conversation_id
                           AND seq >= :from_seq
                           AND replaced_at IS NULL
                           AND id IS DISTINCT FROM CAST(:preserve_part_id AS varchar)
                        RETURNING id, call_id
                        """
                    ),
                    {
                        "now": now,
                        "conversation_id": conversation_id,
                        "from_seq": int(from_seq),
                        "preserve_part_id": preserve_part_id,
                    },
                )
                replaced_parts = [
                    (str(row.id), str(row.call_id) if row.call_id is not None else None) for row in result
                ]
                rows_affected = len(replaced_parts)
                if rows_affected:
                    params: dict[str, Any] = {
                        "now": now,
                        "conversation_id": conversation_id,
                    }
                    inner_expr = "extra_metadata::jsonb"
                    for index, key in enumerate(clear_metadata_keys):
                        placeholder = f"metadata_key_{index}"
                        inner_expr = f"({inner_expr} - :{placeholder})"
                        params[placeholder] = key
                    checkpoint_base = inner_expr
                    metadata_assignment = (
                        "extra_metadata = CASE WHEN "
                        "jsonb_typeof(extra_metadata::jsonb->'llm_memory_checkpoint'->'covered_until_seq') = 'number' "
                        "AND extra_metadata::jsonb->'llm_memory_checkpoint'->'covered_until_seq' "
                        ">= to_jsonb(CAST(:from_seq AS bigint)) "
                        f"THEN jsonb_set({checkpoint_base}, '{{llm_memory_checkpoint}}', 'null'::jsonb) "
                        f"ELSE {checkpoint_base} END"
                    )
                    params["from_seq"] = from_seq
                    set_clauses = [
                        "replay_version = replay_version + 1",
                        "append_seq = append_seq + 1",
                        "structural_version = structural_version + 1",
                        "updated_at = :now",
                    ]
                    set_clauses.append(metadata_assignment)
                    update_sql = "UPDATE conversations SET " + ", ".join(set_clauses) + " WHERE id = :conversation_id"  # noqa: S608  # QRY-5[literal-fragment]: literal SET clauses; metadata keys are bind params
                    await scoped.execute(text(update_sql), params)
            if replaced_parts and session is None:
                await notify_conversation_stream_changed(conversation_id)
            return replaced_parts
        except SQLAlchemyError as e:
            e.add_note(
                f"Failed to mark conversation parts replaced conversation_id={conversation_id} from_seq={from_seq}"
            )
            raise

    async def mark_conversation_part_replaced(
        self, conversation_id: str, part_id: str, *, session: AsyncSession | None = None
    ) -> bool:
        """Soft-remove one internal part from the active conversation view."""
        try:
            async with write_scope(self.db, session) as scoped:
                await _fence_root_turn(scoped, conversation_id)
                result = await scoped.execute(
                    text(
                        """
                        UPDATE conversation_parts
                           SET replaced_at = :now
                         WHERE id = :part_id
                           AND conversation_id = :conversation_id
                           AND replaced_at IS NULL
                        """
                    ),
                    {
                        "now": utc_now_aware(),
                        "part_id": part_id,
                        "conversation_id": conversation_id,
                    },
                )
                replaced = (cast(CursorResult[Any], result).rowcount or 0) > 0  # stubs type DML execute() as Result
                if replaced:
                    await scoped.execute(
                        text(
                            """
                            UPDATE conversations
                               SET replay_version = replay_version + 1,
                                   append_seq = append_seq + 1,
                                   structural_version = structural_version + 1,
                                   updated_at = :now
                             WHERE id = :conversation_id
                            """
                        ),
                        {"now": utc_now_aware(), "conversation_id": conversation_id},
                    )
            if replaced and session is None:
                await notify_conversation_stream_changed(conversation_id)
            return replaced
        except SQLAlchemyError as e:
            e.add_note(f"Failed to mark conversation part replaced part_id={part_id}")
            raise

    async def list_conversation_root_call_ids_with_prefix(
        self,
        *,
        conversation_id: str,
        base_root_call_id: str,
        variant_separator: str,
        session: AsyncSession | None = None,
    ) -> list[str]:
        """List active root executions that are the base handle or its variants.

        Matches exactly ``base_root_call_id`` plus ``base + separator + suffix``,
        never a mere string prefix — so a handle that happens to start with
        another handle's text is not pulled into the group.

        Handles embed ``_`` (``agent_<8hex>``) and the variant separator is
        ``__v``, every one of which LIKE would otherwise read as a
        single-character wildcard and widen the match. The caller drives the
        returned ids into a soft delete, so the literal part of the pattern is
        escaped and matched under an explicit ``ESCAPE`` clause.
        """
        async with session_scope(self.db, session) as session:
            rows = await session.execute(
                text(
                    """
                    SELECT DISTINCT root_call_id
                      FROM conversation_parts
                     WHERE conversation_id = :conversation_id
                       AND replaced_at IS NULL
                       AND root_call_id IS NOT NULL
                       AND (root_call_id = :base OR root_call_id LIKE :variant_pattern ESCAPE '\\')
                     ORDER BY root_call_id
                    """
                ),
                {
                    "conversation_id": conversation_id,
                    "base": base_root_call_id,
                    "variant_pattern": _escape_like_pattern(f"{base_root_call_id}{variant_separator}") + "%",
                },
            )
            return [str(row.root_call_id) for row in rows]

    async def _replace_response_roots_in_session(
        self, session: AsyncSession, conversation_id: str, root_call_ids: Sequence[str]
    ) -> list[tuple[str, str | None]]:
        now = utc_now_aware()
        result = await session.execute(
            text(
                """
                UPDATE conversation_parts
                   SET replaced_at = :now
                 WHERE conversation_id = :conversation_id
                   AND root_call_id = ANY(:root_call_ids)
                   AND part_type <> 'user'
                   AND replaced_at IS NULL
                RETURNING id, call_id
                """
            ),
            {
                "now": now,
                "conversation_id": conversation_id,
                "root_call_ids": list(root_call_ids),
            },
        )
        replaced_parts = [(str(row.id), str(row.call_id) if row.call_id is not None else None) for row in result]
        if replaced_parts:
            await session.execute(
                text(
                    """
                    UPDATE conversations
                       SET replay_version = replay_version + 1,
                           append_seq = append_seq + 1,
                           structural_version = structural_version + 1,
                           updated_at = :now
                     WHERE id = :conversation_id
                    """
                ),
                {"now": now, "conversation_id": conversation_id},
            )
        return replaced_parts

    async def select_conversation_compare_variant(
        self, conversation_id: str, kept_root_call_id: str, *, selector_user_id: str
    ) -> tuple[list[str], list[tuple[str, str | None]], SelectedResponseWriter | None]:

        tenant_id = cast(str, resolved_tenant_name())
        pending_stops: list[tuple[str, dict[str, Any]]] = []
        async with write_scope(self.db, None) as scoped:
            writer = await response_write_fences.select_response_writer_in_session(
                scoped, conversation_id, kept_root_call_id
            )
            roots = (
                list(writer.response_root_call_ids)
                if writer is not None
                else await self.list_conversation_root_call_ids_with_prefix(
                    conversation_id=conversation_id,
                    base_root_call_id=cast(str, compare_variant_group(kept_root_call_id)),
                    variant_separator=COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR,
                    session=scoped,
                )
            )
            await scoped.execute(text("SELECT id FROM conversations WHERE id=:id FOR UPDATE"), {"id": conversation_id})
            await require_conversation_access(
                conversation_id, selector_user_id, required_access_level="editor", session=scoped
            )
            if kept_root_call_id not in roots:
                raise ValueError("Selected compare response does not exist in this conversation")
            if writer is not None and writer.cancellation_handles:
                pending_stops = await subtree_cancellation.enqueue_response_stops_in_session(
                    scoped,
                    selected=writer,
                    conversation_id=conversation_id,
                    selector_user_id=selector_user_id,
                    tenant_id=tenant_id,
                    scope_partition_key=current_runtime_scope_partition(),
                )
            discarded = [root for root in roots if root != kept_root_call_id]
            replaced = await self._replace_response_roots_in_session(scoped, conversation_id, discarded)
        for job_id, request_payload in pending_stops:
            assert writer is not None
            try:
                subtree_cancellation.schedule_subtree_cancellation(
                    job_id, request_payload, tenant_id=tenant_id, user_id=writer.actor_id
                )
            except Exception as exc:  # noqa: BLE001 — the committed queued job retains delivery ownership
                logger.warning(
                    "Response Stop wake was not confirmed; its durable job is retained",
                    event="compare_selection.stop_wake_unavailable",
                    data={"conversation_id": conversation_id, "job_id": job_id, "error_type": type(exc).__name__},
                    exc_info=True,
                )
        if replaced:
            await notify_conversation_stream_changed(conversation_id)
        return roots, replaced, writer
