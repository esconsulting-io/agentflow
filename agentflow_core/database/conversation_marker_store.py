"""Read and resolve conversation markers in the caller’s tenant transaction."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast as typing_cast

from sqlalchemy import (
    CursorResult,
    Select,
    and_,
    desc,
    exists,
    func,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database import row_mapping
from agentflow_core.database.base import (
    ATTENTION_REMINDERS_METADATA_KEY,
    CONVERSATION_ATTENTION_PRIORITIES,
    GOAL_MARKER_SOURCE_TYPE,
    ConversationMarkerData,
)
from agentflow_core.database.conversation_pages import ConversationPagePosition
from agentflow_core.database.conversation_stream_notifications import (
    notify_conversation_stream_changed,
)
from agentflow_core.database.legacy_offset import with_legacy_offset
from agentflow_core.database.migration_models import (
    ArtifactInstance,
    ConversationMarker,
    GoalRun,
)
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


@dataclass(frozen=True, slots=True)
class ConversationMarkerStore:
    db: PostgreSQLSessionPool

    # Conversation marker operations
    async def create_conversation_marker(
        self, marker: ConversationMarkerData, *, session: AsyncSession | None = None
    ) -> ConversationMarkerData:
        """Create a conversation marker."""
        try:
            async with write_scope(self.db, session) as scoped:
                db_marker = ConversationMarker(
                    id=marker.id,
                    conversation_id=marker.conversation_id,
                    user_id=marker.user_id,
                    kind=marker.kind,
                    state=marker.state,
                    source_type=marker.source_type,
                    source_id=marker.source_id,
                    value=marker.value,
                    created_at=marker.created_at,
                    updated_at=marker.updated_at,
                    resolved_at=marker.resolved_at,
                )
                scoped.add(db_marker)
                await scoped.flush()
            if session is None:
                await notify_conversation_stream_changed(marker.conversation_id)
            return row_mapping.conversation_marker_to_data(db_marker)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to create conversation marker {marker.id}")
            raise

    async def get_conversation_marker(
        self, marker_id: str, *, session: AsyncSession | None = None
    ) -> ConversationMarkerData | None:
        """Get a conversation marker by ID."""
        try:
            async with session_scope(self.db, session) as scoped:
                db_marker = await scoped.get(ConversationMarker, marker_id)
                return row_mapping.conversation_marker_to_data(db_marker) if db_marker else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get conversation marker {marker_id}")
            raise

    async def update_conversation_marker(
        self,
        marker_id: str,
        updates: Mapping[str, object],
        *,
        session: AsyncSession | None = None,
    ) -> ConversationMarkerData | None:
        """Update a conversation marker."""
        try:
            async with write_scope(self.db, session) as scoped:
                db_marker = await scoped.get(ConversationMarker, marker_id)
                if not db_marker:
                    return None

                if "value" in updates and not isinstance(updates["value"], dict):
                    raise ValueError("Conversation marker value must be a JSON object")
                row_mapping.apply_updates(db_marker, updates)
                db_marker.updated_at = utc_now_aware()
                if typing_cast(str, db_marker.state) == "resolved" and db_marker.resolved_at is None:
                    db_marker.resolved_at = db_marker.updated_at
                await scoped.flush()
            if session is None:
                await notify_conversation_stream_changed(db_marker.conversation_id)
            return row_mapping.conversation_marker_to_data(db_marker)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to update conversation marker {marker_id}")
            raise

    async def resolve_conversation_marker(
        self, marker_id: str, *, session: AsyncSession | None = None
    ) -> ConversationMarkerData | None:
        """Resolve a conversation marker."""
        now = utc_now_aware()
        async with write_scope(self.db, session) as scoped:
            await scoped.execute(
                select(GoalRun.id)
                .join(
                    ConversationMarker,
                    and_(
                        ConversationMarker.source_type == GOAL_MARKER_SOURCE_TYPE,
                        ConversationMarker.source_id == GoalRun.id,
                    ),
                )
                .where(ConversationMarker.id == marker_id)
                .with_for_update(of=GoalRun)
            )
            result = await scoped.execute(
                select(ConversationMarker).where(ConversationMarker.id == marker_id).with_for_update()
            )
            marker = result.scalar_one_or_none()
            if marker is None:
                return None
            marker.state = "resolved"
            marker.updated_at = now
            marker.resolved_at = now
            await self._clear_goal_attention_reminders_in_session(scoped, [marker])
        if session is None:
            await notify_conversation_stream_changed(marker.conversation_id)
        return row_mapping.conversation_marker_to_data(marker)

    async def resolve_conversation_attention_markers(
        self,
        *,
        conversation_id: str,
        user_id: str,
        marker_ids: Sequence[str],
        session: AsyncSession | None = None,
    ) -> list[ConversationMarkerData] | None:
        """Validate and resolve an attention-marker batch atomically."""
        now = utc_now_aware()
        async with write_scope(self.db, session) as scoped:
            await scoped.execute(
                select(GoalRun.id)
                .join(
                    ConversationMarker,
                    and_(
                        ConversationMarker.source_type == GOAL_MARKER_SOURCE_TYPE,
                        ConversationMarker.source_id == GoalRun.id,
                    ),
                )
                .where(ConversationMarker.id.in_(marker_ids))
                .order_by(GoalRun.id)
                .with_for_update(of=GoalRun)
            )
            result = await scoped.execute(
                select(ConversationMarker)
                .where(ConversationMarker.id.in_(marker_ids))
                .order_by(ConversationMarker.id)
                .with_for_update()
            )
            markers_by_id = {marker.id: marker for marker in result.scalars().all()}
            if any(
                marker_id not in markers_by_id
                or markers_by_id[marker_id].conversation_id != conversation_id
                or markers_by_id[marker_id].kind not in CONVERSATION_ATTENTION_PRIORITIES
                or markers_by_id[marker_id].user_id not in (None, user_id)
                for marker_id in marker_ids
            ):
                return None
            markers = [markers_by_id[marker_id] for marker_id in marker_ids]
            for marker in markers:
                marker.state = "resolved"
                marker.updated_at = now
                marker.resolved_at = now
            await self._clear_goal_attention_reminders_in_session(scoped, markers)
        if session is None:
            await notify_conversation_stream_changed(conversation_id)
        return [row_mapping.conversation_marker_to_data(marker) for marker in markers]

    @staticmethod
    async def _clear_goal_attention_reminders_in_session(
        session: AsyncSession,
        markers: Sequence[ConversationMarker],
    ) -> None:
        goal_ids: set[str] = set()
        for marker in markers:
            source_type = typing_cast(str, marker.source_type)
            source_id = typing_cast(str | None, marker.source_id)
            if source_type == GOAL_MARKER_SOURCE_TYPE and source_id is not None:
                goal_ids.add(source_id)
        if not goal_ids:
            return
        await session.execute(
            text(
                """
                UPDATE goal_runs
                SET extra_metadata = extra_metadata - CAST(:reminder_metadata_key AS text)
                WHERE id = ANY(CAST(:goal_ids AS text[]))
                  AND extra_metadata ? CAST(:reminder_metadata_key AS text)
                """
            ),
            {
                "goal_ids": list(goal_ids),
                "reminder_metadata_key": ATTENTION_REMINDERS_METADATA_KEY,
            },
        )

    @staticmethod
    def _marker_attribute_filter_clauses(
        *,
        user_id: str | None,
        kind: str | None,
        state: str | None,
    ) -> list[Any]:
        """Build marker visibility and attribute filters shared by read paths."""
        clauses: list[Any] = []
        if user_id is not None:
            clauses.append(
                or_(
                    ConversationMarker.user_id == user_id,
                    ConversationMarker.user_id.is_(None),
                )
            )
        if kind:
            clauses.append(ConversationMarker.kind == kind)
        if state:
            clauses.append(ConversationMarker.state == state)
        return clauses

    @classmethod
    def _marker_filter_clauses(
        cls,
        *,
        conversation_id: str,
        user_id: str | None,
        kind: str | None,
        state: str | None,
    ) -> list[Any]:
        """Build filters shared by single-conversation marker list and count reads."""
        return [
            ConversationMarker.conversation_id == conversation_id,
            *cls._marker_attribute_filter_clauses(user_id=user_id, kind=kind, state=state),
        ]

    def conversation_markers_query(
        self,
        conversation_id: str,
        *,
        user_id: str | None = None,
        kind: str | None = None,
        state: str | None = None,
        limit: int | None = 100,
        after: ConversationPagePosition | None = None,
    ) -> Select[tuple[ConversationMarker]]:
        clauses = self._marker_filter_clauses(
            conversation_id=conversation_id,
            user_id=user_id,
            kind=kind,
            state=state,
        )
        order = (desc(ConversationMarker.updated_at), desc(ConversationMarker.id))
        stmt = select(ConversationMarker).where(*clauses).order_by(*order)
        if after is not None:
            stmt = stmt.where(
                tuple_(ConversationMarker.updated_at, ConversationMarker.id) < (after.updated_at, after.id)
            )
        if limit is not None:
            stmt = stmt.limit(limit)
        return stmt

    async def list_conversation_markers(
        self,
        conversation_id: str,
        *,
        user_id: str | None = None,
        kind: str | None = None,
        state: str | None = None,
        limit: int | None = 100,
        after: ConversationPagePosition | None = None,
        legacy_offset: int = 0,
        session: AsyncSession | None = None,
    ) -> list[ConversationMarkerData]:
        """List markers for a conversation."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = self.conversation_markers_query(
                    conversation_id,
                    user_id=user_id,
                    kind=kind,
                    state=state,
                    limit=limit,
                    after=after,
                )
                result = await scoped.execute(with_legacy_offset(stmt, legacy_offset))
                return [row_mapping.conversation_marker_to_data(marker) for marker in result.scalars().all()]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list conversation markers for {conversation_id}")
            raise

    async def list_conversation_markers_for_conversations(
        self,
        conversation_ids: Sequence[str],
        *,
        user_id: str | None = None,
        kind: str | None = None,
        state: str | None = None,
        limit_per_conversation: int | None = 100,
        session: AsyncSession | None = None,
    ) -> list[ConversationMarkerData]:
        """List markers for multiple conversations with one query.

        Results retain the single-conversation ordering within each sorted
        conversation, and the optional limit is applied independently to each
        conversation rather than across the combined result set.
        """
        conversation_scope = list(dict.fromkeys(conversation_ids))
        if not conversation_scope:
            return []
        try:
            async with session_scope(self.db, session) as scoped:
                clauses = [
                    ConversationMarker.conversation_id.in_(conversation_scope),
                    *self._marker_attribute_filter_clauses(user_id=user_id, kind=kind, state=state),
                ]
                if limit_per_conversation is None:
                    stmt = (
                        select(ConversationMarker)
                        .where(*clauses)
                        .order_by(ConversationMarker.conversation_id, desc(ConversationMarker.updated_at))
                    )
                else:
                    ranked_markers = (
                        select(
                            ConversationMarker.id.label("marker_id"),
                            func.row_number()
                            .over(
                                partition_by=ConversationMarker.conversation_id,
                                order_by=desc(ConversationMarker.updated_at),
                            )
                            .label("marker_rank"),
                        )
                        .where(*clauses)
                        .subquery()
                    )
                    stmt = (
                        select(ConversationMarker)
                        .join(ranked_markers, ranked_markers.c.marker_id == ConversationMarker.id)
                        .where(ranked_markers.c.marker_rank <= limit_per_conversation)
                        .order_by(ConversationMarker.conversation_id, desc(ConversationMarker.updated_at))
                    )
                result = await scoped.execute(stmt)
                return [row_mapping.conversation_marker_to_data(marker) for marker in result.scalars().all()]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list conversation markers for {len(conversation_scope)} conversations")
            raise

    async def count_conversation_markers(
        self,
        conversation_id: str,
        *,
        user_id: str | None = None,
        kind: str | None = None,
        state: str | None = None,
        session: AsyncSession | None = None,
    ) -> int:
        """Count markers matching the same filters as ``list_conversation_markers``."""
        try:
            async with session_scope(self.db, session) as scoped:
                clauses = self._marker_filter_clauses(
                    conversation_id=conversation_id,
                    user_id=user_id,
                    kind=kind,
                    state=state,
                )
                stmt = select(func.count()).select_from(ConversationMarker).where(*clauses)
                return int((await scoped.execute(stmt)).scalar_one())
        except SQLAlchemyError as e:
            e.add_note(f"Failed to count conversation markers for {conversation_id}")
            raise

    async def resolve_terminal_approval_markers(
        self, terminal_statuses: Sequence[str], *, session: AsyncSession | None = None
    ) -> int:
        """Repair attention left active by an already-resolved approval's lost stream."""
        terminal_approval = exists().where(
            ArtifactInstance.id == ConversationMarker.source_id,
            ArtifactInstance.conversation_id == ConversationMarker.conversation_id,
            ArtifactInstance.artifact_type == "approval_request",
            ArtifactInstance.state["status"].as_string().in_(terminal_statuses),
        )
        now = func.timezone("UTC", func.clock_timestamp())
        async with write_scope(self.db, session) as session:
            result = await session.execute(
                update(ConversationMarker)
                .where(
                    ConversationMarker.kind == "needs_approval",
                    ConversationMarker.source_type == "approval_request",
                    ConversationMarker.state == "active",
                    terminal_approval,
                )
                .values(state="resolved", resolved_at=now, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            return typing_cast(CursorResult[Any], result).rowcount  # stubs type DML execute() as Result
