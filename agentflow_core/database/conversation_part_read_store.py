"""Read conversation parts and their trace payloads in the same tenant session."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import String, and_, any_, bindparam, case, func, or_, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import set_committed_value

from agentflow_core.database import conversation_part_queries
from agentflow_core.database.base import (
    AGENT_TEXT_PART_TYPE,
    ConversationPartData,
)
from agentflow_core.database.connection import require_canonical_tenant_session
from agentflow_core.database.legacy_offset import with_legacy_offset
from agentflow_core.database.migration_models import (
    ConversationPart,
    active_parts_filter,
    visible_message_flag_predicates,
    visible_root_message_part_filter,
)
from agentflow_core.execution_contract import (
    CACHED_TOOL_RESULT_KEY,
    EXECUTION_REQUEST_PART_TYPES,
    EXECUTION_RESPONSE_PART_TYPES,
)
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


@dataclass(frozen=True, slots=True)
class ConversationPartReadStore:
    db: PostgreSQLSessionPool

    async def get_conversation_parts(
        self,
        conversation_id: str,
        parent_call_id: str | None = "__unset__",
        limit: int | None = None,
        min_seq: int | None = None,
        part_type: str | None = None,
        part_types: Collection[str] | None = None,
        root_call_id: str | None = None,
        extra_metadata_contains: JsonObject | None = None,
        include_replaced: bool = False,
        omit_summarized_tool_output: bool = False,
        *,
        max_seq: int | None = None,
        part_ids: Collection[str] | None = None,
        hydrate_trace_payloads: bool = True,
        newest_first: bool = False,
        root_scope_only: bool = False,
        session: AsyncSession | None = None,
    ) -> list[ConversationPartData]:
        """Get conversation parts ordered by seq (descending when ``newest_first``).

        Args:
            conversation_id: The conversation ID.
            parent_call_id: If "__unset__" (default), return all parts.
                If None, return only root-level parts (parent_call_id IS NULL).
                If a string, return parts with that specific parent_call_id.
            limit: Max number of parts to return. `None` returns all parts.
            min_seq: If provided, only return parts with seq > min_seq
                (strict greater, matching the ``DatabaseBackend`` contract
                and the "parts newer than what's cached" semantics the
                history rebuilder and memory-checkpoint callers expect).
            max_seq: If provided, include only parts at or before this sequence.
            part_type: If provided, only return parts with this exact type.
            part_types: If provided, only return parts whose type is in this set.
            root_call_id: If provided, only return parts for this root call.
            hydrate_trace_payloads: Load diagnostic phase payloads. LLM replay
                retains the lightweight rows for sequence accounting but skips
                their unused compressed payloads.
            include_replaced: If true, bypass the active-view filter and
                return rows whose turn has been superseded. Cancellation
                cares about runtime execution state regardless of UI
                visibility — replaced rows still in ``running`` /
                ``processing`` need their cancel tokens flipped.
            root_scope_only: If true, return only root parts and the direct
                children of root executions — the scope the root history
                rebuilder replays — excluding nested sub-agent internals.
        """

        async def _load_parts(db_session: AsyncSession) -> list[ConversationPartData]:
            stmt = conversation_part_queries.conversation_parts_query(
                conversation_id,
                parent_call_id=parent_call_id,
                limit=limit,
                min_seq=min_seq,
                max_seq=max_seq,
                part_type=part_type,
                part_types=part_types,
                root_call_id=root_call_id,
                extra_metadata_contains=extra_metadata_contains,
                include_replaced=include_replaced,
                newest_first=newest_first,
                root_scope_only=root_scope_only,
            )
            if part_ids is not None:
                stmt = stmt.where(
                    ConversationPart.id == any_(bindparam("recovery_part_ids", list(part_ids), type_=ARRAY(String)))
                )
            if omit_summarized_tool_output:
                # The cached summary renders in place of these outputs, which can hold every
                # row of a dataset; never transfer them for summary-only readers.
                summarized = (
                    func.jsonb_typeof(ConversationPart.extra_metadata[CACHED_TOOL_RESULT_KEY]["summary"]) == "object"
                )
                visible_stmt = stmt.add_columns(
                    case((summarized, None), else_=ConversationPart.output_data).label("visible_output_data")
                ).options(defer(ConversationPart.output_data))
                parts = []
                for part, visible_output_data in (await db_session.execute(visible_stmt)).all():
                    set_committed_value(part, "output_data", visible_output_data)
                    parts.append(part)
            else:
                parts = (await db_session.execute(stmt)).scalars().all()
            part_data = [conversation_part_queries.conversation_part_to_data(p) for p in parts]
            if hydrate_trace_payloads:
                return await conversation_part_queries.hydrate_trace_phase_payloads(db_session, part_data)
            return part_data

        try:
            if session is not None:
                await require_canonical_tenant_session(session)
                return await _load_parts(session)
            async with session_scope(self.db, None) as owned_session:
                return await _load_parts(owned_session)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get conversation parts for {conversation_id}")
            raise

    async def count_scope_execution_requests_by_status(
        self,
        conversation_id: str,
        parent_call_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> dict[str, int]:
        """Count the tool and sub-agent calls made directly in one execution scope, by status, in one query."""
        async with session_scope(self.db, session) as scoped:
            result = await scoped.execute(
                select(ConversationPart.status, func.count())
                .where(
                    ConversationPart.conversation_id == conversation_id,
                    ConversationPart.parent_call_id == parent_call_id,
                    ConversationPart.part_type.in_(("tool_request", "sub_agent_request")),
                    active_parts_filter(),
                )
                .group_by(ConversationPart.status)
            )
            return {str(status): int(count) for status, count in result.all()}

    async def get_first_conversation_part_contents(
        self,
        conversation_ids: Collection[str],
        *,
        part_type: str,
        extra_metadata_contains: JsonObject,
        content_limit: int,
        session: AsyncSession | None = None,
    ) -> dict[str, str | None]:
        """Return the earliest matching active part content for each conversation in one query."""
        if not conversation_ids:
            return {}
        if content_limit < 1:
            raise ValueError("content_limit must be positive")

        async with session_scope(self.db, session) as scoped:
            ranked_parts = (
                select(
                    ConversationPart.conversation_id.label("conversation_id"),
                    func.left(ConversationPart.content, content_limit).label("content"),
                    func.row_number()
                    .over(
                        partition_by=ConversationPart.conversation_id,
                        order_by=(
                            ConversationPart.seq,
                            ConversationPart.started_at,
                            ConversationPart.id,
                        ),
                    )
                    .label("part_rank"),
                )
                .where(
                    ConversationPart.conversation_id.in_(conversation_ids),
                    active_parts_filter(),
                    ConversationPart.part_type == part_type,
                    ConversationPart.extra_metadata.contains(extra_metadata_contains),
                )
                .subquery("first_conversation_parts")
            )
            result = await scoped.execute(
                select(ranked_parts.c.conversation_id, ranked_parts.c.content).where(ranked_parts.c.part_rank == 1)
            )
            return {str(conversation_id): content for conversation_id, content in result.all()}

    async def get_conversation_parts_around_seqs(
        self,
        conversation_id: str,
        anchor_seqs: Collection[int],
        *,
        radius: int,
        parent_call_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> list[ConversationPartData]:
        """Load the visible message parts within ``radius`` positions of any anchor, in one statement.

        Positions count visible user/assistant/tool parts in seq order, so a
        hidden or non-message part never shrinks a window. Overlapping windows
        share rows; the result is ordered by seq.
        """
        if radius < 0:
            raise ValueError("radius must be non-negative")
        if not anchor_seqs:
            return []
        conditions = [
            ConversationPart.conversation_id == conversation_id,
            active_parts_filter(),
            *visible_message_flag_predicates(),
            ConversationPart.part_type.in_(
                {
                    "user",
                    AGENT_TEXT_PART_TYPE,
                    *EXECUTION_REQUEST_PART_TYPES,
                    *EXECUTION_RESPONSE_PART_TYPES,
                }
            ),
        ]
        if parent_call_id is not None:
            conditions.append(ConversationPart.parent_call_id == parent_call_id)
        order = (ConversationPart.seq, ConversationPart.started_at, ConversationPart.id)
        visible = (
            select(
                ConversationPart.id.label("part_id"),
                ConversationPart.seq.label("seq"),
                func.row_number().over(order_by=order).label("position"),
            )
            .where(*conditions)
            .cte("visible_parts")
        )
        anchors = select(visible.c.position).where(visible.c.seq.in_(sorted(set(anchor_seqs)))).cte("anchor_positions")
        near_anchor = (
            select(anchors.c.position).where(func.abs(anchors.c.position - visible.c.position) <= radius).exists()
        )
        statement = (
            select(ConversationPart)
            .join(visible, visible.c.part_id == ConversationPart.id)
            .where(near_anchor)
            .order_by(*order)
        )
        try:
            async with session_scope(self.db, session) as scoped:
                parts = (await scoped.execute(statement)).scalars().all()
                part_data = [conversation_part_queries.conversation_part_to_data(part) for part in parts]
                return await conversation_part_queries.hydrate_trace_phase_payloads(scoped, part_data)
        except SQLAlchemyError as e:
            e.add_note(
                f"Failed to load bounded conversation windows conversation_id={conversation_id} "
                f"anchor_count={len(anchor_seqs)}"
            )
            raise

    async def get_latest_root_user_part_before_seq(
        self,
        conversation_id: str,
        before_seq: int,
        *,
        session: AsyncSession | None = None,
    ) -> ConversationPartData | None:
        """Get the latest visible root user part before ``before_seq``."""
        statement = (
            select(ConversationPart)
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.seq < before_seq,
                ConversationPart.parent_call_id.is_(None),
                ConversationPart.part_type == "user",
                active_parts_filter(),
                *visible_message_flag_predicates(),
            )
            .order_by(ConversationPart.seq.desc(), ConversationPart.started_at.desc(), ConversationPart.id.desc())
            .limit(1)
        )
        try:
            async with session_scope(self.db, session) as scoped:
                db_part = (await scoped.execute(statement)).scalar_one_or_none()
                if db_part is None:
                    return None
                hydrated = await conversation_part_queries.hydrate_trace_phase_payloads(
                    scoped, [conversation_part_queries.conversation_part_to_data(db_part)]
                )
                return hydrated[0]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get latest root user part before seq {before_seq} in {conversation_id}")
            raise

    async def list_conversation_message_parts(
        self,
        conversation_id: str,
        *,
        limit: int = 50,
        after_seq: int | None = None,
        newest: bool = False,
        legacy_offset: int = 0,
        session: AsyncSession | None = None,
    ) -> tuple[list[ConversationPartData], int]:
        """Flat user/assistant message parts in ``seq`` order (unique per conversation) after ``after_seq``, or the
        newest ``limit`` of them; ``total`` counts every visible message."""
        message_filter = and_(ConversationPart.conversation_id == conversation_id, *visible_root_message_part_filter())
        page_filter = message_filter if after_seq is None else and_(message_filter, ConversationPart.seq > after_seq)
        try:
            async with session_scope(self.db, session) as scoped:
                total = await scoped.scalar(select(func.count()).select_from(ConversationPart).where(message_filter))
                order = ConversationPart.seq.desc() if newest else ConversationPart.seq
                stmt = with_legacy_offset(
                    select(ConversationPart).where(page_filter).order_by(order).limit(limit), legacy_offset
                )
                parts = sorted((await scoped.execute(stmt)).scalars().all(), key=lambda part: part.seq)
                return [conversation_part_queries.conversation_part_to_data(part) for part in parts], int(total or 0)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list conversation messages for {conversation_id}")
            raise

    async def count_visible_root_message_parts(
        self, conversation_id: str, *, session: AsyncSession | None = None
    ) -> int:
        """Count active root user/assistant message parts visible to users."""
        message_filter = and_(
            ConversationPart.conversation_id == conversation_id,
            *visible_root_message_part_filter(),
        )
        try:
            async with session_scope(self.db, session) as scoped:
                total = await scoped.scalar(select(func.count()).select_from(ConversationPart).where(message_filter))
                return int(total or 0)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to count visible conversation messages for {conversation_id}")
            raise

    async def get_pending_conversation_inputs(
        self,
        conversation_id: str,
        parent_call_id: str,
        exclude_part_ids: set[str] | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> list[ConversationPartData]:
        """Read scoped incoming user messages not yet appended to the conversation.

        Historical injected rows remain readable. Rows consumed inline by the retired
        wait protocol stay excluded so claim recovery never delivers them twice.
        """
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        active_parts_filter(),
                        ConversationPart.parent_call_id == parent_call_id,
                        ConversationPart.part_type == "user",
                        or_(
                            ConversationPart.extra_metadata["message_kind"].astext == "parent_agent_message",
                            ConversationPart.extra_metadata["injected"].astext == "true",
                        ),
                        text("(extra_metadata->>'reply_consumed_inline') IS DISTINCT FROM 'true'"),
                    )
                    .order_by(ConversationPart.seq)
                )
                result = await scoped.execute(stmt)
                parts = result.scalars().all()
                if exclude_part_ids:
                    parts = [p for p in parts if p.id not in exclude_part_ids]
                return [conversation_part_queries.conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get pending injections for {parent_call_id} in {conversation_id}")
            raise

    async def get_root_deliverable_system_event_parts_after_seq(
        self,
        conversation_id: str,
        after_seq: int,
        trigger_types: frozenset[str],
        exclude_part_ids: set[str] | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> list[ConversationPartData]:
        """Root-scope user-authored system events of ``trigger_types`` after ``after_seq``.

        Returns active ``system_event`` parts scoped to the root conversation
        (``parent_call_id IS NULL``) whose ``extra_metadata.trigger_type`` is one
        of ``trigger_types`` and whose ``seq`` is strictly greater than
        ``after_seq``, ordered by seq and excluding ``exclude_part_ids``.

        The caller passes the registry's mid-turn deliverable kinds (artifact
        actions, non-blocking question answers): user input that must reach a
        running root agent before its next model call. ``artifact_summary``
        upserts are never deliverable: they mutate in place at their original
        seq and are not new-information events.
        """
        if not trigger_types:
            raise ValueError("trigger_types must name at least one deliverable system-event trigger type")
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        active_parts_filter(),
                        ConversationPart.parent_call_id.is_(None),
                        ConversationPart.part_type == "system_event",
                        ConversationPart.seq > after_seq,
                        ConversationPart.extra_metadata["trigger_type"].astext.in_(sorted(trigger_types)),
                    )
                    .order_by(ConversationPart.seq)
                )
                result = await scoped.execute(stmt)
                parts = result.scalars().all()
                if exclude_part_ids:
                    parts = [p for p in parts if p.id not in exclude_part_ids]
                return [conversation_part_queries.conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get deliverable system events after seq {after_seq} in {conversation_id}")
            raise

    async def get_latest_conversation_part_by_id_prefix(
        self,
        conversation_id: str,
        id_prefix: str,
        *,
        session: AsyncSession | None = None,
    ) -> ConversationPartData | None:
        """Newest part in a conversation whose id starts with ``id_prefix``.

        The caller owns the id scheme; this only knows that ids are prefixed and
        that "newest" means highest ``seq``. Reads walk the
        ``(conversation_id, seq)`` index backwards and stop at the first match,
        so the cost is the distance from the tail to that part, not the size of
        the conversation.
        """
        statement = (
            select(ConversationPart)
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.id.startswith(id_prefix),
            )
            .order_by(ConversationPart.seq.desc())
            .limit(1)
        )
        try:
            async with session_scope(self.db, session) as scoped:
                db_part = (await scoped.execute(statement)).scalars().first()
        except SQLAlchemyError as e:
            e.add_note(f"Failed to read latest conversation part with prefix {id_prefix!r}")
            raise
        return conversation_part_queries.conversation_part_to_data(db_part) if db_part is not None else None

    async def get_conversation_part(
        self,
        part_id: str,
        *,
        conversation_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> ConversationPartData | None:
        """Fetch a single conversation part, optionally scoped to a conversation."""
        statement = select(ConversationPart).where(ConversationPart.id == part_id)
        if conversation_id is not None:
            statement = statement.where(ConversationPart.conversation_id == conversation_id)

        try:
            async with session_scope(self.db, session) as scoped:
                db_part = (await scoped.execute(statement)).scalar_one_or_none()
                if db_part is None:
                    return None
                hydrated = await conversation_part_queries.hydrate_trace_phase_payloads(
                    scoped, [conversation_part_queries.conversation_part_to_data(db_part)]
                )
                return hydrated[0]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get conversation part {part_id}")
            raise

    async def get_feedback_turn_parts(
        self, conversation_id: str, part_id: str, *, session: AsyncSession | None = None
    ) -> list[ConversationPartData]:
        """Project only the target turn's root metadata, then reuse canonical timeline grouping."""

        # Content and tool payloads never cross this query boundary. User/background roots
        # delimit the same turns as TimelineBuilder, including compare-variant siblings.
        statement = text("""
            WITH roots AS NOT MATERIALIZED (
                SELECT id, seq, part_type, root_call_id,
                       jsonb_strip_nulls(jsonb_build_object(
                           'background', extra_metadata->'background',
                           'interaction_event_type', extra_metadata->'interaction_event_type',
                           'approval_event_type', extra_metadata->'approval_event_type'
                       )) AS extra_metadata
                FROM conversation_parts
                WHERE conversation_id=:conversation_id AND parent_call_id IS NULL
                  AND replaced_at IS NULL AND (status IS NULL OR status <> 'pending_reflection')
            ), boundaries AS NOT MATERIALIZED (
                SELECT *, part_type='user' OR (
                    part_type='agent_text'
                    AND COALESCE(extra_metadata->>'interaction_event_type',
                                 extra_metadata->>'approval_event_type', '') = ''
                    AND extra_metadata->'background' IS NOT NULL
                    AND extra_metadata->'background' NOT IN ('false'::jsonb, 'null'::jsonb, '0'::jsonb, '""'::jsonb)
                ) AS starts_turn FROM roots
            ), target AS (SELECT * FROM boundaries WHERE id=:part_id), bounds AS (
                SELECT COALESCE((SELECT seq FROM boundaries WHERE starts_turn AND seq<=target.seq
                                 ORDER BY seq DESC LIMIT 1), 0) AS first_seq,
                       COALESCE((SELECT seq FROM boundaries WHERE starts_turn AND seq>target.seq
                                 ORDER BY seq LIMIT 1),
                                9223372036854775807) AS end_seq
                FROM target
            )
            SELECT roots.* FROM roots, bounds WHERE roots.seq>=bounds.first_seq AND roots.seq<bounds.end_seq
            ORDER BY roots.seq, roots.id
        """)
        async with session_scope(self.db, session) as scoped:
            rows = (
                await scoped.execute(statement, {"conversation_id": conversation_id, "part_id": part_id})
            ).mappings()
            parts = [ConversationPartData(conversation_id=conversation_id, **dict(row)) for row in rows]
        return parts
