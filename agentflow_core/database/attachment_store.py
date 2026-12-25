"""Attachment rows: create, read, search and link attachments to conversation parts."""

# pyright: reportCallIssue=false, reportArgumentType=false

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
import json
from typing import TYPE_CHECKING, Any, cast as typing_cast

from sqlalchemy import (
    CursorResult,
    Select,
    and_,
    exists,
    func,
    or_,
    select,
    text,
    true,
    tuple_,
)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database._postgresql_helpers import (
    _attachment_link_conflicts,
    _escape_like_pattern,
    _utc_position,
)
from agentflow_core.database.base import (
    AttachmentData,
)
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.legacy_offset import with_legacy_offset
from agentflow_core.database.migration_models import (
    ArtifactInstance,
    Attachment,
    Conversation,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.json_types import JsonObject

logger = get_logger()


def _attachment_not_held_by_draft() -> Any:
    """A file a sub-agent saved stays out of attachment listings while its saved_file artifact is a draft."""
    return ~exists().where(
        ArtifactInstance.conversation_id == Attachment.conversation_id,
        ArtifactInstance.draft_owner_call_id.is_not(None),
        ArtifactInstance.artifact_type == "saved_file",
        ArtifactInstance.content["file_id"].as_string() == Attachment.id,
    )


if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


@dataclass(frozen=True, slots=True)
class AttachmentStore:
    """Attachment rows: create, read, search and link attachments to conversation parts."""

    db: PostgreSQLSessionPool

    async def create_attachment(
        self, attachment: AttachmentData, *, session: AsyncSession | None = None
    ) -> AttachmentData:
        """Create a new attachment record.

        Handles idempotency: if attachment_id already exists, returns existing record.
        """

        try:
            async with write_scope(self.db, session) as session:
                db_attachment = Attachment(
                    id=attachment.id,
                    conversation_id=attachment.conversation_id,
                    part_id=attachment.part_id,
                    filename=attachment.filename,
                    file_type=attachment.file_type,
                    file_size=attachment.file_size,
                    content_type=attachment.content_type,
                    extra_metadata=attachment.metadata,
                    uploaded_at=attachment.uploaded_at,
                )
                try:
                    # A savepoint keeps a duplicate insert from aborting the caller's transaction.
                    async with session.begin_nested():
                        session.add(db_attachment)
                except IntegrityError:
                    # Idempotency: retries/double-submits may re-insert same attachment_id
                    # Treat as success and return the existing row
                    existing = await session.get(Attachment, attachment.id)
                    if existing is not None:
                        logger.debug(f"Attachment {attachment.id} already exists, returning existing")
                        return self._attachment_to_data(existing)
                    raise  # Re-raise if it wasn't a duplicate key error
                return self._attachment_to_data(db_attachment)

        except SQLAlchemyError as e:
            e.add_note(f"Failed to create attachment {attachment.id}")
            raise

    async def get_attachment(self, attachment_id: str, *, session: AsyncSession | None = None) -> AttachmentData | None:
        """Get an attachment by ID."""
        try:
            async with session_scope(self.db, session) as scoped:
                db_attachment = await scoped.get(Attachment, attachment_id)
                return self._attachment_to_data(db_attachment) if db_attachment else None

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get attachment {attachment_id}")
            raise

    async def get_attachments_by_ids(
        self, attachment_ids: Sequence[str], *, session: AsyncSession
    ) -> list[AttachmentData]:
        """Read an attachment batch without opening nested sessions."""
        if not attachment_ids:
            return []
        result = await session.execute(select(Attachment).where(Attachment.id.in_(attachment_ids)))
        return [self._attachment_to_data(row) for row in result.scalars().all()]

    async def update_attachment_metadata(
        self, attachment_id: str, metadata: JsonObject, *, session: AsyncSession | None = None
    ) -> bool:
        """Replace attachment metadata while preserving the durable original row."""
        try:
            async with write_scope(self.db, session) as session:
                db_attachment = await session.get(Attachment, attachment_id)
                if not db_attachment:
                    logger.warning(
                        "update_attachment_metadata: row not found",
                        event="attachment.update_metadata.not_found",
                        data={"attachment_id": attachment_id},
                    )
                    return False
                db_attachment.extra_metadata = metadata
                return True
        except SQLAlchemyError as e:
            e.add_note(f"Failed to update attachment {attachment_id} metadata")
            raise

    async def merge_attachment_metadata(
        self, attachment_id: str, patch: JsonObject, *, session: AsyncSession | None = None
    ) -> bool:
        """Set the keys of ``patch`` in an attachment's metadata in one UPDATE, keeping every other key."""
        try:
            async with write_scope(self.db, session) as session:
                result = await session.execute(
                    text(
                        """
                        UPDATE attachments
                        SET extra_metadata = extra_metadata::jsonb || CAST(:patch AS jsonb)
                        WHERE id = :attachment_id AND extra_metadata IS NOT NULL
                        """
                    ),
                    {"patch": json.dumps(patch), "attachment_id": attachment_id},
                )
                return (typing_cast(CursorResult[Any], result).rowcount or 0) > 0  # stubs type DML execute() as Result
        except SQLAlchemyError as e:
            e.add_note(f"Failed to merge attachment {attachment_id} metadata")
            raise

    async def delete_attachment(self, attachment_id: str) -> bool:
        """Delete an attachment record."""
        try:
            async with write_scope(self.db, None) as session:
                row = await session.get(Attachment, attachment_id)
                if not row:
                    return False
                await session.delete(row)
                return True
        except SQLAlchemyError as e:
            e.add_note(f"Failed to delete attachment {attachment_id}")
            raise

    @staticmethod
    def conversation_attachments_query(conversation_id: str) -> Select[tuple[Attachment]]:
        return (
            select(Attachment)
            .where(
                Attachment.conversation_id == conversation_id,
                _attachment_not_held_by_draft(),
            )
            .order_by(Attachment.uploaded_at.desc())
            .limit(100)
        )

    async def get_conversation_attachments(
        self,
        conversation_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> list[AttachmentData]:
        """Get the newest attachments for a conversation."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = self.conversation_attachments_query(conversation_id)
                result = await scoped.execute(stmt)
                attachments = result.scalars().all()

                return [self._attachment_to_data(att) for att in attachments]

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get attachments for conversation {conversation_id}")
            raise

    async def search_attachments(
        self,
        query: str = "",
        file_type: str | None = None,
        file_types: Sequence[str] | None = None,
        size_category: str | None = None,
        conversation_id: str | None = None,
        agent_id: str | None = None,
        viewer_user_id: str | None = None,
        scope_partition_key: str | None = None,
        limit: int = 100,
        after: tuple[datetime, str] | None = None,
        source: str | None = None,
        content_hash: str | None = None,
        filename: str | None = None,
        content_type: str | None = None,
        *,
        legacy_offset: int = 0,
        session: AsyncSession | None = None,
    ) -> list[AttachmentData]:
        """Matching attachments, newest first, after the ``(uploaded_at, id)`` position ``after``."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = select(Attachment).where(
                    *self._attachment_search_filters(
                        query=query,
                        file_type=file_type,
                        file_types=file_types,
                        size_category=size_category,
                        conversation_id=conversation_id,
                        agent_id=agent_id,
                        viewer_user_id=viewer_user_id,
                        scope_partition_key=scope_partition_key,
                        source=source,
                        content_hash=content_hash,
                        filename=filename,
                        content_type=content_type,
                    )
                )
                if after is not None:
                    stmt = stmt.where(tuple_(Attachment.uploaded_at, Attachment.id) < _utc_position(after))
                stmt = stmt.order_by(Attachment.uploaded_at.desc(), Attachment.id.desc()).limit(limit)

                result = await scoped.execute(with_legacy_offset(stmt, legacy_offset))
                attachments = result.scalars().all()

                return [self._attachment_to_data(att) for att in attachments]

        except SQLAlchemyError as e:
            e.add_note("Failed to search attachments")
            raise

    async def search_attachments_page(
        self,
        *,
        query: str,
        file_type: str | None,
        conversation_id: str | None,
        generated: bool | None,
        viewer_user_id: str | None,
        scope_partition_key: str | None,
        limit: int,
        after: tuple[datetime, str] | None,
        session: AsyncSession | None = None,
    ) -> tuple[list[AttachmentData], int]:
        """One page of matching attachments, newest first after ``after``, with the total match count in one statement.

        ``generated`` selects agent-produced attachments (a provenance ``source`` tag) when true and user uploads
        when false. An empty page returns a zero total.
        """
        try:
            async with session_scope(self.db, session) as scoped:
                filters = self._attachment_search_filters(
                    query=query,
                    file_type=file_type,
                    file_types=None,
                    size_category=None,
                    conversation_id=conversation_id,
                    agent_id=None,
                    viewer_user_id=viewer_user_id,
                    scope_partition_key=scope_partition_key,
                )
                if generated is not None:
                    source = Attachment.extra_metadata["source"].as_string()
                    filters.append(source.is_not(None) if generated else source.is_(None))
                total = select(func.count()).select_from(Attachment).where(*filters).scalar_subquery()
                if after is not None:
                    filters.append(tuple_(Attachment.uploaded_at, Attachment.id) < _utc_position(after))
                stmt = select(Attachment, total.label("total")).where(*filters)
                stmt = stmt.order_by(Attachment.uploaded_at.desc(), Attachment.id.desc()).limit(limit)
                rows = (await scoped.execute(stmt)).all()
                total = int(rows[0].total) if rows else 0
                return [self._attachment_to_data(row.Attachment) for row in rows], total
        except SQLAlchemyError as e:
            e.add_note("Attachment search failed")
            raise

    async def count_attachments(
        self,
        query: str = "",
        file_type: str | None = None,
        file_types: Sequence[str] | None = None,
        size_category: str | None = None,
        conversation_id: str | None = None,
        agent_id: str | None = None,
        viewer_user_id: str | None = None,
        scope_partition_key: str | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> int:
        """Count attachments using the same filters as ``search_attachments``."""
        async with session_scope(self.db, session) as scoped:
            stmt = select(func.count(Attachment.id)).where(
                *self._attachment_search_filters(
                    query=query,
                    file_type=file_type,
                    file_types=file_types,
                    size_category=size_category,
                    conversation_id=conversation_id,
                    agent_id=agent_id,
                    viewer_user_id=viewer_user_id,
                    scope_partition_key=scope_partition_key,
                )
            )

            result = await scoped.execute(stmt)
            return int(result.scalar_one())

    async def count_uploaded_by(self, user_id: str, *, session: AsyncSession | None = None) -> int:
        """Every attachment the user has stored, linked to a conversation or not."""
        async with session_scope(self.db, session) as scoped:
            result = await scoped.execute(
                select(func.count())
                .select_from(Attachment)
                .where(Attachment.extra_metadata["uploaded_by_user_id"].as_string() == user_id)
            )
            return int(result.scalar_one())

    def _attachment_search_filters(
        self,
        *,
        query: str,
        file_type: str | None,
        file_types: Sequence[str] | None,
        size_category: str | None,
        conversation_id: str | None,
        agent_id: str | None,
        viewer_user_id: str | None,
        scope_partition_key: str | None,
        source: str | None = None,
        content_hash: str | None = None,
        filename: str | None = None,
        content_type: str | None = None,
    ) -> list[Any]:
        filters: list[Any] = [_attachment_not_held_by_draft()]
        if query:
            filters.append(Attachment.filename.ilike(f"%{_escape_like_pattern(query)}%", escape="\\"))
        if file_type:
            filters.append(Attachment.file_type == file_type)
        if file_types:
            filters.append(Attachment.file_type.in_(file_types))
        if size_category == "small":
            filters.append(Attachment.file_size < 1024 * 1024)
        elif size_category == "medium":
            filters.append(and_(Attachment.file_size >= 1024 * 1024, Attachment.file_size <= 10 * 1024 * 1024))
        elif size_category == "large":
            filters.append(Attachment.file_size > 10 * 1024 * 1024)
        if conversation_id:
            filters.append(Attachment.conversation_id == conversation_id)
        if agent_id:
            filters.append(Attachment.extra_metadata["agent_id"].as_string() == agent_id)
        if source is not None:
            filters.append(Attachment.extra_metadata["source"].as_string() == source)
        if content_hash is not None:
            filters.append(Attachment.extra_metadata["content_hash"].as_string() == content_hash)
        if filename is not None:
            filters.append(Attachment.filename == filename)
        if content_type is not None:
            filters.append(Attachment.content_type == content_type)
        if viewer_user_id is not None:
            scope_filter = (
                true() if scope_partition_key is None else Conversation.scope_partition_key == scope_partition_key
            )
            linked_visible = and_(
                Attachment.conversation_id.is_not(None),
                exists().where(
                    Conversation.id == Attachment.conversation_id,
                    Conversation.live(),
                    scope_filter,
                    ConversationGrantStore.conversation_grant_exists(
                        user_id=viewer_user_id, required_access_level="viewer"
                    ),
                ),
            )
            unlinked_visible = and_(
                Attachment.conversation_id.is_(None),
                Attachment.extra_metadata["uploaded_by_user_id"].as_string() == viewer_user_id,
            )
            filters.append(or_(linked_visible, unlinked_visible))
        return filters

    async def update_attachment_part(
        self,
        attachment_id: str,
        part_id: str,
        conversation_id: str | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Link an attachment to a conversation part after the part is created."""
        try:
            async with write_scope(self.db, session) as session:
                db_attachment = await session.get(Attachment, attachment_id)
                if not db_attachment:
                    logger.warning(
                        "update_attachment_part: row not found",
                        event="attachment.update_part.not_found",
                        data={"attachment_id": attachment_id, "part_id": part_id, "conversation_id": conversation_id},
                    )
                    return False
                if _attachment_link_conflicts(db_attachment, part_id=part_id, conversation_id=conversation_id):
                    logger.error(
                        "update_attachment_part: attachment already linked to another target",
                        event="attachment.update_part.link_conflict",
                        data={"attachment_id": attachment_id, "part_id": part_id, "conversation_id": conversation_id},
                    )
                    return False

                db_attachment.part_id = part_id
                if conversation_id and not typing_cast(str | None, db_attachment.conversation_id):
                    db_attachment.conversation_id = conversation_id
                return True

        except SQLAlchemyError as e:
            e.add_note(f"Failed to update attachment {attachment_id} part")
            raise

    def _attachment_to_data(self, db_attachment: Attachment) -> AttachmentData:
        return AttachmentData(
            id=db_attachment.id,
            conversation_id=db_attachment.conversation_id,
            part_id=db_attachment.part_id,
            filename=db_attachment.filename,
            file_type=db_attachment.file_type,
            file_size=db_attachment.file_size,
            content_type=db_attachment.content_type,
            metadata=db_attachment.extra_metadata,
            uploaded_at=db_attachment.uploaded_at,
        )
