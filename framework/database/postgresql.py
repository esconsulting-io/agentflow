# pyright: reportCallIssue=false, reportArgumentType=false
"""
PostgreSQL implementation of the database interface.

This module provides the concrete implementation for PostgreSQL database operations.

With the database-per-tenant architecture,
each tenant gets their own PostgreSQL database. This means:
- No tenant_id filtering needed (the database IS the tenant)
- User identity comes from Auth0 JWT (stored as auth0_user_id string)
"""

from __future__ import annotations

from datetime import datetime
import json
from typing import Any
import uuid

from sqlalchemy import Integer, and_, cast, desc, exists, func, or_, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from framework.database.base import (
    ArtifactData,
    AttachmentData,
    ConversationData,
    ConversationPartData,
    DatabaseConfig,
    DatabaseInterface,
    ExecutionMetricData,
    MemoryBlockData,
    PromptConfigData,
    UserSettingsData,
)
from framework.database.migration_models import (
    Agent,
    Artifact,
    Attachment,
    Conversation,
    ConversationPart,
    ExecutionMetric,
    MemoryBlock,
    PromptConfig,
    ToolModel,
    UserSettings,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from framework.utils.datetime_utils import utc_now_aware, utc_now_naive

logger = get_logger()


class PostgreSQLDatabase(DatabaseInterface):
    """PostgreSQL implementation of the database interface."""

    def __init__(self, config: DatabaseConfig):
        super().__init__(config)
        self.engine: AsyncEngine | None = None
        self._async_session_factory: sessionmaker | None = None

    @property
    def async_session_factory(self) -> sessionmaker:
        """Session factory — raises if database not initialized."""
        if self._async_session_factory is None:
            raise RuntimeError("Database not initialized — call initialize() first")
        return self._async_session_factory

    async def initialize(self) -> None:
        """Initialize the PostgreSQL connection and schema."""
        try:
            # Create async engine
            self.engine = create_async_engine(
                self.config.connection_string,
                pool_size=self.config.pool_size,
                max_overflow=self.config.max_overflow,
                pool_timeout=self.config.pool_timeout,
                pool_recycle=self.config.pool_recycle,
                pool_pre_ping=True,
                echo=self.config.echo,
            )

            # Create session factory
            self._async_session_factory = sessionmaker(bind=self.engine, class_=AsyncSession, expire_on_commit=False)

            # Note: Tables are created by Alembic migrations, not auto-creation
            # This prevents conflicts between SQLAlchemy auto-creation and Alembic migrations

            logger.info("PostgreSQL database initialized successfully")

        except Exception as e:
            logger.error(f"Failed to initialize PostgreSQL database: {e}")
            raise

    async def close(self) -> None:
        """Close the database connection."""
        if self.engine:
            await self.engine.dispose()
            logger.info("PostgreSQL database connection closed")

    async def health_check(self) -> bool:
        """Check if the database is healthy and reachable."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(text("SELECT 1"))
                return result.scalar() == 1
        except (ConnectionError, RuntimeError, OSError) as e:
            logger.error(f"Database health check failed: {e}")
            return False

    # ---------------------------------------------------------------------------
    # Field-name mapping helpers
    # ---------------------------------------------------------------------------
    # SQLAlchemy's declarative Base reserves the ``metadata`` attribute for the
    # MetaData registry, so all ORM models use ``extra_metadata`` as the column
    # name.  The Pydantic / service layer uses the friendlier ``metadata`` name.
    # This mapping ensures generic update helpers translate correctly.
    _FIELD_TO_COLUMN: dict[str, str] = {"metadata": "extra_metadata"}

    def _apply_updates(
        self,
        db_obj: Any,
        updates: dict[str, Any],
        *,
        skip_keys: set[str] | None = None,
        skip_none: bool = False,
    ) -> None:
        """Apply a dict of updates to a SQLAlchemy model, mapping field names to column names."""
        for key, value in updates.items():
            if skip_keys and key in skip_keys:
                continue
            if skip_none and value is None:
                continue
            column = self._FIELD_TO_COLUMN.get(key, key)
            if hasattr(db_obj, column):
                setattr(db_obj, column, value)

    # Conversation operations
    async def create_conversation(self, conversation: ConversationData) -> ConversationData:
        """Create a new conversation."""
        try:
            async with self.async_session_factory() as session:
                db_conversation = Conversation(
                    conversation_id=conversation.conversation_id,
                    user_id=conversation.user_id,  # Auth0 user ID string
                    title=conversation.title,
                    agent_id=conversation.agent_id,
                    agent_config=conversation.agent_config,
                    extra_metadata=conversation.metadata,
                    created_at=conversation.created_at,
                    updated_at=conversation.updated_at,
                    is_active=conversation.is_active,
                )
                session.add(db_conversation)
                await session.commit()
                return self._conversation_to_data(db_conversation)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create conversation {conversation.conversation_id}: {e}")
            raise

    async def get_conversation(self, conversation_id: str) -> ConversationData | None:
        """Get a conversation by ID."""
        try:
            async with self.async_session_factory() as session:
                db_conversation = await session.get(Conversation, conversation_id)
                return self._conversation_to_data(db_conversation) if db_conversation else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation {conversation_id}: {e}")
            raise

    async def update_conversation(self, conversation_id: str, updates: dict[str, Any]) -> ConversationData | None:
        """Update a conversation."""
        try:
            async with self.async_session_factory() as session:
                db_conversation = await session.get(Conversation, conversation_id)
                if not db_conversation:
                    return None

                self._apply_updates(db_conversation, updates)
                db_conversation.updated_at = utc_now_naive()

                await session.commit()
                return self._conversation_to_data(db_conversation)

        except SQLAlchemyError as e:
            logger.error(f"Failed to update conversation {conversation_id}: {e}", exc_info=True)
            raise

    async def merge_conversation_metadata(self, conversation_id: str, metadata_delta: dict[str, Any]) -> None:
        """Atomically merge metadata_delta into a conversation's metadata using JSONB ||.

        Avoids a read-before-write by issuing a single UPDATE with a JSONB merge
        expression. Concurrent updates are safe because the merge is atomic at the
        DB level.
        """
        try:
            async with self.async_session_factory() as session:
                stmt = text(
                    """
                    UPDATE conversations
                    SET extra_metadata = (
                        COALESCE(extra_metadata::jsonb, '{}'::jsonb) || CAST(:delta AS jsonb)
                    ),
                    updated_at = :updated_at
                    WHERE conversation_id = :conversation_id
                    """
                )
                await session.execute(
                    stmt,
                    {
                        "delta": json.dumps(metadata_delta),
                        "updated_at": utc_now_naive(),
                        "conversation_id": conversation_id,
                    },
                )
                await session.commit()
        except SQLAlchemyError as e:
            logger.error(f"Failed to merge conversation metadata for {conversation_id}: {e}", exc_info=True)
            raise

    async def compare_and_set_memory_checkpoint(
        self,
        conversation_id: str,
        checkpoint: dict[str, Any],
        expected_updated_at: str | None,
    ) -> bool:
        """
        Atomically compare-and-set the llm_memory_checkpoint inside conversation metadata.
        """
        checkpoint_json = json.dumps(checkpoint)
        try:
            async with self.async_session_factory() as session:
                stmt = text(
                    """
                    UPDATE conversations
                    SET extra_metadata = (
                        jsonb_set(
                            COALESCE(extra_metadata::jsonb, '{}'::jsonb),
                            '{llm_memory_checkpoint}',
                            CAST(:checkpoint_json AS jsonb),
                            true
                        )
                    )::json,
                    updated_at = :updated_at
                    WHERE conversation_id = :conversation_id
                      AND (
                        :expected_updated_at IS NULL
                        OR COALESCE(
                            extra_metadata::jsonb -> 'llm_memory_checkpoint' ->> 'updated_at', ''
                        ) = :expected_updated_at
                      )
                    RETURNING conversation_id
                    """
                )
                result = await session.execute(
                    stmt,
                    {
                        "conversation_id": conversation_id,
                        "checkpoint_json": checkpoint_json,
                        "expected_updated_at": expected_updated_at,
                        "updated_at": utc_now_naive(),
                    },
                )
                row = result.first()
                await session.commit()
                return row is not None
        except SQLAlchemyError as e:
            logger.error(
                "Failed CAS update for memory checkpoint conversation_id=%s: %s",
                conversation_id,
                e,
            )
            raise

    async def list_conversations(
        self,
        user_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        agent_id: str | None = None,
        source_ref_id: str | None = None,
        source: str | None = None,
        exclude_source: str | None = None,
    ) -> list[ConversationData]:
        """List conversations with pagination, optionally filtered by user.

        When `user_id` is provided, matches conversations where the user is
        either the row owner OR the trigger-firer stamped into
        extra_metadata.triggered_by_user_id at journey-instance creation.
        This lets record owners (owner path) and workflow enrollers (firer
        path) both see journey-sourced chats in their "my chats" list.
        """
        try:
            async with self.async_session_factory() as session:
                stmt = select(Conversation).where(Conversation.is_active)

                if user_id:
                    stmt = stmt.where(
                        or_(
                            Conversation.user_id == user_id,
                            Conversation.extra_metadata["triggered_by_user_id"].as_string() == user_id,
                        )
                    )

                if agent_id:
                    stmt = stmt.where(Conversation.agent_id == agent_id)

                if source_ref_id:
                    stmt = stmt.where(
                        Conversation.extra_metadata["source_ref"]["playbookUuid"].as_string() == source_ref_id
                    )

                if source:
                    stmt = stmt.where(Conversation.extra_metadata["source"].as_string() == source)

                if exclude_source:
                    stmt = stmt.where(
                        or_(
                            Conversation.extra_metadata["source"].is_(None),
                            Conversation.extra_metadata["source"].as_string() != exclude_source,
                        )
                    )

                stmt = stmt.order_by(desc(Conversation.updated_at)).limit(limit).offset(offset)
                result = await session.execute(stmt)
                conversations = result.scalars().all()

                return [self._conversation_to_data(conv) for conv in conversations]

        except SQLAlchemyError as e:
            logger.error(f"Failed to list conversations: {e}")
            raise

    async def delete_conversation(self, conversation_id: str) -> bool:
        """Delete a conversation and all related data."""
        try:
            async with self.async_session_factory() as session:
                db_conversation = await session.get(Conversation, conversation_id)
                if not db_conversation:
                    return False

                await session.delete(db_conversation)
                await session.commit()
                return True

        except SQLAlchemyError as e:
            logger.error(f"Failed to delete conversation {conversation_id}: {e}")
            raise

    async def reserve_conversation_seq_block(self, conversation_id: str, block_size: int) -> int:
        """Atomically reserve a contiguous seq block for a conversation."""
        if block_size <= 0:
            raise ValueError("block_size must be > 0")
        try:
            async with self.async_session_factory() as session:
                stmt = text(
                    """
                    UPDATE conversations
                    SET next_seq = next_seq + :block_size,
                        updated_at = now()
                    WHERE conversation_id = :conversation_id
                    RETURNING next_seq - :block_size AS start_seq
                    """
                )
                result = await session.execute(
                    stmt,
                    {"conversation_id": conversation_id, "block_size": int(block_size)},
                )
                row = result.first()
                if row is None:
                    raise ValueError(f"Conversation not found: {conversation_id}")
                await session.commit()
                return int(row.start_seq)
        except SQLAlchemyError as e:
            logger.error(f"Failed to reserve seq block for conversation {conversation_id}: {e}")
            raise

    # Conversation Parts operations
    async def create_conversation_part(self, part: ConversationPartData) -> ConversationPartData:
        """Create a new conversation part record."""
        try:
            async with self.async_session_factory() as session:
                db_part = ConversationPart(
                    part_id=part.part_id,
                    conversation_id=part.conversation_id,
                    part_type=part.part_type,
                    seq=part.seq,
                    content=part.content,
                    enrichment_data=part.enrichment_data,
                    call_id=part.call_id,
                    parent_call_id=part.parent_call_id,
                    root_call_id=part.root_call_id,
                    tool_name=part.tool_name,
                    input_data=part.input_data,
                    output_data=part.output_data,
                    error_info=part.error_info,
                    status=part.status,
                    started_at=part.started_at or utc_now_naive(),
                    completed_at=part.completed_at,
                    duration_ms=part.duration_ms,
                    display_metadata=part.display_metadata,
                    extra_metadata=part.extra_metadata,
                )
                session.add(db_part)
                await session.commit()
                return self._conversation_part_to_data(db_part)
        except SQLAlchemyError as e:
            logger.error(f"Failed to create conversation part {part.part_id}: {e}")
            raise

    async def update_conversation_part(self, part_id: str, updates: dict[str, Any]) -> ConversationPartData | None:
        """Update an existing conversation part record."""
        try:
            async with self.async_session_factory() as session:
                db_part = await session.get(ConversationPart, part_id)
                if not db_part:
                    logger.debug(f"Conversation part {part_id} not found")
                    return None

                for key, value in updates.items():
                    if hasattr(db_part, key):
                        if key in ["completed_at", "started_at"] and isinstance(value, str):
                            try:
                                parsed_dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
                                value = parsed_dt.replace(tzinfo=None)
                            except (ValueError, AttributeError):
                                continue
                        setattr(db_part, key, value)

                if updates.get("status") in ["completed", "failed", "cancelled"] and not db_part.completed_at:
                    db_part.completed_at = utc_now_naive()

                await session.commit()
                return self._conversation_part_to_data(db_part)
        except SQLAlchemyError as e:
            logger.error(f"Failed to update conversation part {part_id}: {e}")
            raise

    async def complete_execution_part_atomic(
        self,
        *,
        request_part_id: str,
        response_part_id: str,
        request_updates: dict[str, Any],
        response_part_template: ConversationPartData,
        response_updates: dict[str, Any],
    ) -> ConversationPartData | None:
        """Apply request UPDATE + response UPSERT in a single transaction.

        Without this, a connection drop between the request UPDATE and the
        response INSERT/UPDATE leaves the request row marked ``completed``
        with no matching response — clients then see "execution finished"
        with no output. Wrapping all three operations in one session makes
        the completion all-or-nothing.
        """
        try:
            async with self.async_session_factory() as session:
                request_row = await session.get(ConversationPart, request_part_id)
                if request_row is None:
                    return None

                for key, value in request_updates.items():
                    if hasattr(request_row, key):
                        setattr(request_row, key, value)
                terminal_status = request_updates.get("status") in ("completed", "failed", "cancelled")
                if terminal_status and not request_row.completed_at:
                    request_row.completed_at = utc_now_naive()

                response_row = await session.get(ConversationPart, response_part_id)
                if response_row is not None:
                    for key, value in response_updates.items():
                        if hasattr(response_row, key):
                            setattr(response_row, key, value)
                    if (
                        response_updates.get("status") in ("completed", "failed", "cancelled")
                        and not response_row.completed_at
                    ):
                        response_row.completed_at = utc_now_naive()
                else:
                    response_row = ConversationPart(
                        part_id=response_part_template.part_id,
                        conversation_id=response_part_template.conversation_id,
                        part_type=response_part_template.part_type,
                        seq=response_part_template.seq,
                        content=response_part_template.content,
                        enrichment_data=response_part_template.enrichment_data,
                        call_id=response_part_template.call_id,
                        parent_call_id=response_part_template.parent_call_id,
                        root_call_id=response_part_template.root_call_id,
                        tool_name=response_part_template.tool_name,
                        input_data=response_part_template.input_data,
                        output_data=response_part_template.output_data,
                        error_info=response_part_template.error_info,
                        status=response_part_template.status,
                        started_at=response_part_template.started_at or utc_now_naive(),
                        completed_at=response_part_template.completed_at,
                        duration_ms=response_part_template.duration_ms,
                        display_metadata=response_part_template.display_metadata,
                        extra_metadata=response_part_template.extra_metadata,
                    )
                    session.add(response_row)

                await session.commit()
                return self._conversation_part_to_data(response_row)
        except SQLAlchemyError as e:
            logger.error(
                f"Failed to atomically complete execution part "
                f"request={request_part_id} response={response_part_id}: {e}"
            )
            raise

    async def get_conversation_parts(
        self,
        conversation_id: str,
        parent_call_id: str | None = "__unset__",
        limit: int | None = None,
        offset: int = 0,
        min_seq: int | None = None,
    ) -> list[ConversationPartData]:
        """Get conversation parts ordered by seq.

        Args:
            conversation_id: The conversation ID.
            parent_call_id: If "__unset__" (default), return all parts.
                If None, return only root-level parts (parent_call_id IS NULL).
                If a string, return parts with that specific parent_call_id.
            limit: Max number of parts to return. `None` returns all parts.
            offset: Offset for pagination.
            min_seq: If provided, only return parts with seq > min_seq
                (strict greater, matching the ``DatabaseBackend`` contract
                and the "parts newer than what's cached" semantics the
                history rebuilder and memory-checkpoint callers expect).
        """
        try:
            async with self.async_session_factory() as session:
                stmt = select(ConversationPart).where(ConversationPart.conversation_id == conversation_id)
                if min_seq is not None:
                    # Strict greater: callers pass ``min_seq = max_covered_seq``
                    # and expect parts *newer* than that boundary. Using
                    # ``>=`` silently returns the boundary part too, which
                    # (a) makes the history rebuilder's incremental cache
                    # check never see an empty result and always fall
                    # through to a full rebuild, and (b) duplicates the
                    # last summarized part in the memory-checkpoint window.
                    stmt = stmt.where(ConversationPart.seq > min_seq)
                if parent_call_id != "__unset__":
                    if parent_call_id is None:
                        stmt = stmt.where(ConversationPart.parent_call_id.is_(None))
                    else:
                        stmt = stmt.where(ConversationPart.parent_call_id == parent_call_id)
                stmt = stmt.order_by(
                    ConversationPart.seq,
                    ConversationPart.started_at,
                    ConversationPart.part_id,
                )
                if limit is not None:
                    stmt = stmt.limit(limit)
                if offset:
                    stmt = stmt.offset(offset)
                result = await session.execute(stmt)
                parts = result.scalars().all()
                return [self._conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation parts for {conversation_id}: {e}")
            raise

    async def get_conversation_parts_stats(self, conversation_id: str) -> dict[str, Any]:
        """Get aggregate stats for a conversation's parts in a single SQL query."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(
                        ConversationPart.part_type,
                        func.count().label("count"),
                        func.max(ConversationPart.started_at).label("latest"),
                    )
                    .where(ConversationPart.conversation_id == conversation_id)
                    .group_by(ConversationPart.part_type)
                )
                result = await session.execute(stmt)
                rows = result.all()

                type_counts: dict[str, int] = {}
                total = 0
                latest_time = None
                for part_type, count, latest in rows:
                    type_counts[part_type] = count
                    total += count
                    if latest and (latest_time is None or latest > latest_time):
                        latest_time = latest

                return {"type_counts": type_counts, "total": total, "latest_time": latest_time}
        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation parts stats for {conversation_id}: {e}")
            raise

    async def get_parts_by_parent_call_id(
        self, parent_call_id: str, *, limit: int | None = None
    ) -> list[ConversationPartData]:
        """Get parts for a specific parent_call_id ordered by seq ASC."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.parent_call_id == parent_call_id,
                    )
                    .order_by(
                        ConversationPart.seq,
                        ConversationPart.started_at,
                        ConversationPart.part_id,
                    )
                )
                if limit is not None:
                    stmt = stmt.limit(limit)
                result = await session.execute(stmt)
                parts = result.scalars().all()
                return [self._conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get parts by parent_call_id {parent_call_id}: {e}")
            raise

    async def get_parts_by_call_id(self, call_id: str) -> list[ConversationPartData]:
        """Get parts produced within a given call_id scope ordered by seq ASC."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.call_id == call_id,
                    )
                    .order_by(
                        ConversationPart.seq,
                        ConversationPart.started_at,
                        ConversationPart.part_id,
                    )
                )
                result = await session.execute(stmt)
                parts = result.scalars().all()
                return [self._conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get parts by call_id {call_id}: {e}")
            raise

    async def get_sub_agent_history_parts(
        self,
        conversation_id: str,
        tool_name: str,
        before_seq: int,
        *,
        limit: int | None = None,
    ) -> list[ConversationPartData]:
        """Get parts from previous invocations of a named sub-agent in a conversation.

        Finds all prior sub_agent parts with the given tool_name, then loads
        all children (parts whose parent_call_id is one of those sub-agent call_ids),
        ordered by seq. Used to construct scoped sub-agent memory.
        """
        try:
            async with self.async_session_factory() as session:
                # Find prior sub-agent invocation call_ids
                sub_agent_stmt = (
                    select(ConversationPart.call_id)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        ConversationPart.part_type == "sub_agent_request",
                        ConversationPart.tool_name == tool_name,
                        ConversationPart.seq < before_seq,
                    )
                    .order_by(
                        ConversationPart.seq,
                        ConversationPart.started_at,
                        ConversationPart.part_id,
                    )
                )
                result = await session.execute(sub_agent_stmt)
                prior_call_ids = [row[0] for row in result.all()]

                if not prior_call_ids:
                    return []

                # Load all children of those invocations
                children_stmt = (
                    select(ConversationPart)
                    .where(ConversationPart.parent_call_id.in_(prior_call_ids))
                    .order_by(
                        ConversationPart.seq,
                        ConversationPart.started_at,
                        ConversationPart.part_id,
                    )
                )
                if limit is not None:
                    children_stmt = children_stmt.limit(limit)
                result = await session.execute(children_stmt)
                parts = result.scalars().all()
                return [self._conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get sub-agent history for {tool_name} in {conversation_id}: {e}")
            raise

    async def get_pending_injections(
        self,
        conversation_id: str,
        parent_call_id: str,
        exclude_part_ids: set[str] | None = None,
    ) -> list[ConversationPartData]:
        """Get injected user parts scoped to a sub-agent execution.

        Returns user parts with extra_metadata.injected = true that have not
        yet been processed (not in exclude_part_ids).
        """
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        ConversationPart.parent_call_id == parent_call_id,
                        ConversationPart.part_type == "user",
                        text("extra_metadata->>'injected' = 'true'"),
                    )
                    .order_by(ConversationPart.seq)
                )
                result = await session.execute(stmt)
                parts = result.scalars().all()
                if exclude_part_ids:
                    parts = [p for p in parts if p.part_id not in exclude_part_ids]
                return [self._conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            logger.error(
                "Failed to get pending injections for %s in %s: %s",
                parent_call_id,
                conversation_id,
                e,
            )
            raise

    def _conversation_part_to_data(self, db_part: ConversationPart) -> ConversationPartData:
        """Convert database ConversationPart model to ConversationPartData."""
        return ConversationPartData(
            part_id=db_part.part_id,
            conversation_id=db_part.conversation_id,
            part_type=db_part.part_type,
            seq=db_part.seq if db_part.seq is not None else 0,
            content=db_part.content,
            enrichment_data=db_part.enrichment_data,
            call_id=db_part.call_id,
            parent_call_id=db_part.parent_call_id,
            root_call_id=db_part.root_call_id,
            tool_name=db_part.tool_name,
            input_data=db_part.input_data,
            output_data=db_part.output_data,
            error_info=db_part.error_info,
            status=db_part.status,
            started_at=db_part.started_at,
            completed_at=db_part.completed_at,
            duration_ms=db_part.duration_ms,
            display_metadata=db_part.display_metadata,
            extra_metadata=db_part.extra_metadata,
        )

    # Execution metrics operations
    async def create_execution_metric(self, metric: ExecutionMetricData) -> ExecutionMetricData:
        """Create a new execution metric record."""
        try:
            async with self.async_session_factory() as session:
                db_metric = ExecutionMetric(
                    metric_id=metric.metric_id,
                    call_id=metric.call_id,
                    conversation_id=metric.conversation_id,
                    execution_type=metric.execution_type.value,
                    total_tokens=metric.total_tokens,
                    input_tokens=metric.input_tokens,
                    output_tokens=metric.output_tokens,
                    total_cost=metric.total_cost,
                    llm_calls=metric.llm_calls,
                    models_used=metric.models_used,
                    duration_ms=metric.duration_ms,
                    success=metric.success,
                    error_type=metric.error_type,
                    error_message=metric.error_message,
                    custom_metrics=metric.custom_metrics,
                    timestamp=metric.timestamp,
                )
                session.add(db_metric)
                await session.commit()
                return self._execution_metric_to_data(db_metric)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create execution metric {metric.metric_id}: {e}")
            raise

    async def get_execution_metrics(self, call_id: str) -> list[ExecutionMetricData]:
        """Get execution metrics for a call."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ExecutionMetric)
                    .where(ExecutionMetric.call_id == call_id)
                    .order_by(ExecutionMetric.timestamp)
                )

                result = await session.execute(stmt)
                metrics = result.scalars().all()

                return [self._execution_metric_to_data(m) for m in metrics]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get execution metrics for call {call_id}: {e}")
            raise

    async def get_conversation_metrics(self, conversation_id: str) -> list[ExecutionMetricData]:
        """Get all execution metrics for a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ExecutionMetric)
                    .where(ExecutionMetric.conversation_id == conversation_id)
                    .order_by(ExecutionMetric.timestamp)
                )

                result = await session.execute(stmt)
                metrics = result.scalars().all()

                return [self._execution_metric_to_data(m) for m in metrics]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation metrics for {conversation_id}: {e}")
            raise

    async def get_metrics_summary(self, conversation_id: str) -> dict[str, Any]:
        """Get aggregated metrics summary for a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(
                    func.sum(ExecutionMetric.total_tokens).label("total_tokens"),
                    func.sum(ExecutionMetric.input_tokens).label("input_tokens"),
                    func.sum(ExecutionMetric.output_tokens).label("output_tokens"),
                    func.sum(ExecutionMetric.total_cost).label("total_cost"),
                    func.sum(ExecutionMetric.llm_calls).label("llm_calls"),
                    func.count(ExecutionMetric.metric_id).label("total_executions"),
                    # Use boolean cast to integer to avoid SQLAlchemy case/else_ issues across versions
                    func.sum(cast(ExecutionMetric.success, Integer)).label("successful_executions"),
                ).where(ExecutionMetric.conversation_id == conversation_id)

                result = await session.execute(stmt)
                row = result.first()

                if not row:
                    return {}

                return {
                    "total_tokens": row.total_tokens or 0,
                    "input_tokens": row.input_tokens or 0,
                    "output_tokens": row.output_tokens or 0,
                    "total_cost": float(row.total_cost or 0),
                    "llm_calls": row.llm_calls or 0,
                    "total_executions": row.total_executions or 0,
                    "successful_executions": row.successful_executions or 0,
                    "success_rate": ((row.successful_executions / row.total_executions) if row.total_executions else 0),
                }

        except SQLAlchemyError as e:
            logger.error(f"Failed to get metrics summary for conversation {conversation_id}: {e}")
            raise

    # Attachment operations
    async def create_attachment(self, attachment: AttachmentData) -> AttachmentData:
        """Create a new attachment record.

        Handles idempotency: if attachment_id already exists, returns existing record.
        """

        try:
            async with self.async_session_factory() as session:
                db_attachment = Attachment(
                    attachment_id=attachment.attachment_id,
                    conversation_id=attachment.conversation_id,
                    part_id=attachment.part_id,
                    filename=attachment.filename,
                    file_type=attachment.file_type,
                    file_size=attachment.file_size,
                    content_type=attachment.content_type,
                    file_path=attachment.file_path,
                    extra_metadata=attachment.metadata,
                    uploaded_at=attachment.uploaded_at,
                )
                session.add(db_attachment)
                try:
                    await session.commit()
                except IntegrityError:
                    # Idempotency: retries/double-submits may re-insert same attachment_id
                    # Treat as success and return the existing row
                    await session.rollback()
                    existing = await session.get(Attachment, attachment.attachment_id)
                    if existing is not None:
                        logger.debug(f"Attachment {attachment.attachment_id} already exists, returning existing")
                        return self._attachment_to_data(existing)
                    raise  # Re-raise if it wasn't a duplicate key error
                return self._attachment_to_data(db_attachment)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create attachment {attachment.attachment_id}: {e}")
            raise

    async def get_attachment(self, attachment_id: str) -> AttachmentData | None:
        """Get an attachment by ID."""
        try:
            async with self.async_session_factory() as session:
                db_attachment = await session.get(Attachment, attachment_id)
                return self._attachment_to_data(db_attachment) if db_attachment else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get attachment {attachment_id}: {e}")
            raise

    async def get_part_attachments(self, part_id: str) -> list[AttachmentData]:
        """Get attachments for a conversation part."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Attachment).where(Attachment.part_id == part_id).order_by(Attachment.uploaded_at)

                result = await session.execute(stmt)
                attachments = result.scalars().all()

                return [self._attachment_to_data(att) for att in attachments]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get attachments for part {part_id}: {e}")
            raise

    async def delete_attachment(self, attachment_id: str) -> bool:
        """Delete an attachment record."""
        try:
            async with self.async_session_factory() as session:
                db_attachment = await session.get(Attachment, attachment_id)
                if not db_attachment:
                    return False

                await session.delete(db_attachment)
                await session.commit()
                return True

        except SQLAlchemyError as e:
            logger.error(f"Failed to delete attachment {attachment_id}: {e}")
            raise

    async def get_conversation_attachments(
        self,
        conversation_id: str,
        file_type: str | None = None,
        limit: int = 100,
    ) -> list[AttachmentData]:
        """Get attachments for a conversation with optional filtering."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Attachment).where(Attachment.conversation_id == conversation_id)

                if file_type:
                    stmt = stmt.where(Attachment.file_type == file_type)

                stmt = stmt.order_by(Attachment.uploaded_at.desc()).limit(limit)

                result = await session.execute(stmt)
                attachments = result.scalars().all()

                return [self._attachment_to_data(att) for att in attachments]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get attachments for conversation {conversation_id}: {e}")
            raise

    async def search_attachments(
        self,
        query: str = "",
        file_type: str | None = None,
        conversation_id: str | None = None,
        limit: int = 100,
    ) -> list[AttachmentData]:
        """Search attachments by various criteria."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Attachment)

                if query:
                    stmt = stmt.where(Attachment.filename.ilike(f"%{query}%"))

                if file_type:
                    stmt = stmt.where(Attachment.file_type == file_type)

                if conversation_id:
                    stmt = stmt.where(Attachment.conversation_id == conversation_id)

                stmt = stmt.order_by(Attachment.uploaded_at.desc()).limit(limit)

                result = await session.execute(stmt)
                attachments = result.scalars().all()

                return [self._attachment_to_data(att) for att in attachments]

        except SQLAlchemyError as e:
            logger.error(f"Failed to search attachments: {e}")
            raise

    async def update_attachment_part(
        self, attachment_id: str, part_id: str, conversation_id: str | None = None
    ) -> bool:
        """Link an attachment to a conversation part after the part is created."""
        try:
            async with self.async_session_factory() as session:
                db_attachment = await session.get(Attachment, attachment_id)
                if not db_attachment:
                    logger.error(
                        f"update_attachment_part: row not found id={attachment_id} "
                        f"part={part_id} conv={conversation_id}"
                    )
                    return False

                db_attachment.part_id = part_id
                if conversation_id and not db_attachment.conversation_id:
                    db_attachment.conversation_id = conversation_id
                await session.commit()
                return True

        except SQLAlchemyError as e:
            logger.error(f"Failed to update attachment {attachment_id} part: {e}")
            raise

    # Artifact operations
    async def create_artifact(self, artifact: ArtifactData) -> ArtifactData:
        """Create a new artifact record."""
        try:
            async with self.async_session_factory() as session:
                db_artifact = Artifact(
                    artifact_id=artifact.artifact_id,
                    conversation_id=artifact.conversation_id,
                    artifact_type=artifact.artifact_type,
                    content=artifact.content,
                    state=artifact.state,
                    created_by_part_id=artifact.created_by_part_id,
                    updated_by_part_id=artifact.updated_by_part_id,
                )
                session.add(db_artifact)
                await session.commit()
                return self._artifact_to_data(db_artifact)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create artifact {artifact.artifact_id}: {e}")
            raise

    async def get_artifact(self, artifact_id: str) -> ArtifactData | None:
        """Get an artifact by ID."""
        try:
            async with self.async_session_factory() as session:
                db_artifact = await session.get(Artifact, artifact_id)
                return self._artifact_to_data(db_artifact) if db_artifact else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get artifact {artifact_id}: {e}")
            raise

    async def get_artifacts_by_conversation(self, conversation_id: str) -> list[ArtifactData]:
        """Get all artifacts for a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Artifact).where(Artifact.conversation_id == conversation_id).order_by(Artifact.created_at)
                result = await session.execute(stmt)
                artifacts = result.scalars().all()

                return [self._artifact_to_data(a) for a in artifacts]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get artifacts for conversation {conversation_id}: {e}")
            raise

    async def get_artifacts_by_type(
        self,
        artifact_type: str,
        conversation_id: str | None = None,
    ) -> list[ArtifactData]:
        """Get artifacts filtered by type, optionally scoped to a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Artifact).where(Artifact.artifact_type == artifact_type)
                if conversation_id is not None:
                    stmt = stmt.where(Artifact.conversation_id == conversation_id)
                stmt = stmt.order_by(Artifact.created_at)
                result = await session.execute(stmt)
                artifacts = result.scalars().all()

                return [self._artifact_to_data(a) for a in artifacts]

        except SQLAlchemyError as e:
            logger.error(
                "Failed to get artifacts for type %s conversation %s: %s",
                artifact_type,
                conversation_id,
                e,
            )
            raise

    async def update_artifact_state(self, artifact_id: str, state: dict[str, Any]) -> ArtifactData | None:
        """Update an artifact's state (user interaction state like sent, cancelled, etc.)."""
        try:
            artifact, _previous_state = await self._update_artifact_state_locked(
                artifact_id,
                state,
            )
            return artifact

        except SQLAlchemyError as e:
            logger.error(f"Failed to update artifact state {artifact_id}: {e}")
            raise

    async def update_artifact_state_with_previous(
        self,
        artifact_id: str,
        state: dict[str, Any],
    ) -> tuple[ArtifactData | None, dict[str, Any]]:
        """Update artifact state and return the pre-update state snapshot."""
        try:
            return await self._update_artifact_state_locked(artifact_id, state)

        except SQLAlchemyError as e:
            logger.error(f"Failed to update artifact state {artifact_id}: {e}")
            raise

    async def _update_artifact_state_locked(
        self,
        artifact_id: str,
        state: dict[str, Any],
    ) -> tuple[ArtifactData | None, dict[str, Any]]:
        async with self.async_session_factory() as session:
            result = await session.execute(
                select(Artifact).where(Artifact.artifact_id == artifact_id).with_for_update()
            )
            db_artifact = result.scalar_one_or_none()
            if not db_artifact:
                return None, {}

            previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}

            # Lock and merge in one transaction so concurrent PATCHes serialize.
            db_artifact.state = {**previous_state, **state}
            db_artifact.updated_at = utc_now_aware()  # Artifact.updated_at is TIMESTAMPTZ

            await session.commit()
            return self._artifact_to_data(db_artifact), previous_state

    async def update_artifact_content(
        self,
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
        expected_version: int | None = None,
    ) -> ArtifactData | None:
        """Update an artifact's content (agent updating an existing artifact)."""
        try:
            async with self.async_session_factory() as session:
                db_artifact = await session.get(Artifact, artifact_id)
                if not db_artifact:
                    return None

                if expected_version is not None:
                    stored = db_artifact.content
                    stored_ver = stored.get("version") if isinstance(stored, dict) else None
                    if stored_ver is not None and stored_ver != expected_version:
                        raise ValueError(
                            f"Optimistic lock failed: artifact {artifact_id} version is "
                            f"{stored_ver}, expected {expected_version} (concurrent update?)"
                        )

                db_artifact.content = content
                db_artifact.updated_by_part_id = updated_by_part_id
                db_artifact.updated_at = utc_now_aware()  # Artifact.updated_at is TIMESTAMPTZ

                await session.commit()
                return self._artifact_to_data(db_artifact)

        except SQLAlchemyError as e:
            logger.error(f"Failed to update artifact content {artifact_id}: {e}")
            raise

    def _artifact_to_data(self, db_artifact: Artifact) -> ArtifactData:
        """Convert SQLAlchemy Artifact to ArtifactData."""
        return ArtifactData(
            artifact_id=db_artifact.artifact_id,
            conversation_id=db_artifact.conversation_id,
            artifact_type=db_artifact.artifact_type,
            content=db_artifact.content,
            state=db_artifact.state or {},
            created_by_part_id=db_artifact.created_by_part_id,
            updated_by_part_id=db_artifact.updated_by_part_id,
            created_at=db_artifact.created_at,
            updated_at=db_artifact.updated_at,
        )

    async def _assert_agent_name_available(
        self,
        session: AsyncSession,
        *,
        name: str,
        exclude_agent_id: str | None = None,
    ) -> None:
        """Enforce unique agent names (case-insensitive) within a tenant DB."""
        normalized_name = (name or "").strip()
        if not normalized_name:
            raise ValueError("Agent name is required")

        stmt = select(Agent.agent_id).where(func.lower(Agent.name) == normalized_name.lower())
        if exclude_agent_id:
            stmt = stmt.where(Agent.agent_id != exclude_agent_id)
        stmt = stmt.limit(1)

        existing_agent_id = (await session.execute(stmt)).scalar_one_or_none()
        if existing_agent_id:
            raise ValueError(f"Agent name '{normalized_name}' is already in use")

    # Agent operations
    async def create_agent(self, agent: AgentConfig) -> AgentConfig:
        """Create a new agent."""
        try:
            async with self.async_session_factory() as session:
                await self._assert_agent_name_available(session, name=agent.name)
                db_agent = Agent(
                    agent_id=agent.agent_id,
                    name=(agent.name or "").strip(),
                    description=agent.description,
                    icon=agent.icon,
                    created_by_user_id=getattr(agent, "created_by_user_id", None),  # Auth0 user ID string
                    implementation_type=getattr(agent, "implementation_type", "system"),
                    tool_count=agent.tool_count,
                    sub_agent_count=agent.sub_agent_count,
                    llm_config=agent.llm_config,
                    system_prompt=agent.system_prompt,
                    custom_instructions=agent.custom_instructions,
                    additional_context=agent.additional_context,
                    max_turns=agent.max_turns,
                    enable_planning=agent.enable_planning,
                    enable_reflection=agent.enable_reflection,
                    enable_retrieval=agent.enable_retrieval,
                    max_reflection_attempts=agent.max_reflection_attempts,
                    max_conversation_messages=agent.max_conversation_messages,
                    target_conversation_messages=agent.target_conversation_messages,
                    preserve_recent_turns=agent.preserve_recent_turns,
                    extra_metadata=agent.metadata,
                    created_at=agent.created_at,
                    updated_at=agent.updated_at,
                    is_active=agent.is_active,
                )
                session.add(db_agent)
                await session.commit()
                return self._agent_to_data(db_agent)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create agent {agent.agent_id}: {e}")
            raise

    async def get_agent(self, agent_id: str) -> AgentConfig | None:
        """Get an agent by ID."""
        try:
            async with self.async_session_factory() as session:
                db_agent = await session.get(Agent, agent_id)
                return self._agent_to_data(db_agent) if db_agent else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get agent {agent_id}: {e}")
            raise

    async def get_agent_by_name(self, name: str) -> AgentConfig | None:
        """Get an agent by name."""
        try:
            async with self.async_session_factory() as session:
                normalized_name = (name or "").strip()
                if not normalized_name:
                    return None
                stmt = select(Agent).where(
                    func.lower(Agent.name) == normalized_name.lower(),
                    Agent.is_active,
                )
                result = await session.execute(stmt)
                db_agent = result.scalar_one_or_none()
                return self._agent_to_data(db_agent) if db_agent else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get agent by name {name}: {e}")
            raise

    async def update_agent(self, agent_id: str, updates: dict[str, Any]) -> AgentConfig | None:
        """Update an agent."""
        try:
            async with self.async_session_factory() as session:
                db_agent = await session.get(Agent, agent_id)
                if not db_agent:
                    return None

                requested_name = updates.get("name")
                if isinstance(requested_name, str):
                    normalized_name = requested_name.strip()
                    if normalized_name and normalized_name.lower() != (db_agent.name or "").lower():
                        await self._assert_agent_name_available(
                            session,
                            name=normalized_name,
                            exclude_agent_id=agent_id,
                        )
                        updates["name"] = normalized_name

                self._apply_updates(db_agent, updates)
                db_agent.updated_at = utc_now_naive()

                await session.commit()
                return self._agent_to_data(db_agent)

        except SQLAlchemyError as e:
            logger.error(f"Failed to update agent {agent_id}: {e}", exc_info=True)
            raise

    async def list_agents(self, limit: int | None = 50, offset: int = 0, active_only: bool = True) -> list[AgentConfig]:
        """List agents with pagination."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Agent)

                if active_only:
                    stmt = stmt.where(Agent.is_active)

                stmt = stmt.order_by(desc(Agent.updated_at))
                if limit is not None:
                    stmt = stmt.limit(limit).offset(offset)
                result = await session.execute(stmt)
                agents = result.scalars().all()

                return [self._agent_to_data(agent) for agent in agents]

        except SQLAlchemyError as e:
            logger.error(f"Failed to list agents: {e}")
            raise

    async def delete_agent(self, agent_id: str) -> bool:
        """Delete an agent."""
        try:
            async with self.async_session_factory() as session:
                db_agent = await session.get(Agent, agent_id)
                if not db_agent:
                    return False

                await session.delete(db_agent)
                await session.commit()
                return True

        except SQLAlchemyError as e:
            logger.error(f"Failed to delete agent {agent_id}: {e}")
            raise

    async def upsert_agent(self, agent_data: dict[str, Any]) -> AgentConfig:
        """
        Insert or update an agent based on agent_id or name.

        If agent_id is provided and exists, updates that agent.
        If name is provided and exists, updates that agent.
        Otherwise, creates a new agent.

        Args:
            agent_data: Dictionary with agent fields. Must include either 'agent_id' or 'name'.

        Returns:
            The created or updated AgentConfig.
        """
        try:
            async with self.async_session_factory() as session:
                db_agent = None

                # Try to find existing agent by ID first, then by name
                if agent_data.get("agent_id"):
                    db_agent = await session.get(Agent, agent_data["agent_id"])

                if not db_agent and agent_data.get("name"):
                    normalized_name = str(agent_data["name"]).strip()
                    stmt = select(Agent).where(func.lower(Agent.name) == normalized_name.lower())
                    result = await session.execute(stmt)
                    db_agent = result.scalar_one_or_none()

                now = utc_now_naive()

                if db_agent:
                    requested_name = agent_data.get("name")
                    if isinstance(requested_name, str):
                        normalized_name = requested_name.strip()
                        if normalized_name and normalized_name.lower() != (db_agent.name or "").lower():
                            await self._assert_agent_name_available(
                                session,
                                name=normalized_name,
                                exclude_agent_id=str(db_agent.agent_id),
                            )
                            agent_data["name"] = normalized_name

                    # Update existing agent
                    self._apply_updates(
                        db_agent,
                        agent_data,
                        skip_keys={"agent_id", "created_at"},
                        skip_none=True,
                    )
                    db_agent.updated_at = now
                    logger.debug(f"Updated agent '{db_agent.name}' (ID: {db_agent.agent_id})")
                else:
                    # Create new agent

                    agent_id = agent_data.get("agent_id") or str(uuid.uuid4())
                    normalized_name = str(agent_data.get("name") or "").strip()
                    await self._assert_agent_name_available(session, name=normalized_name)

                    db_agent = Agent(
                        agent_id=agent_id,
                        name=normalized_name,
                        description=agent_data.get("description"),
                        icon=agent_data.get("icon"),
                        icon_type=agent_data.get("icon_type", "heroicon"),
                        created_by_user_id=agent_data.get("created_by_user_id"),  # Auth0 user ID string
                        implementation_type=agent_data.get("implementation_type", "system"),
                        tool_count=agent_data.get("tool_count", 0),
                        sub_agent_count=agent_data.get("sub_agent_count", 0),
                        llm_config=agent_data.get("llm_config"),
                        system_prompt=agent_data.get("system_prompt"),
                        custom_instructions=agent_data.get("custom_instructions"),
                        additional_context=agent_data.get("additional_context"),
                        max_turns=agent_data.get("max_turns", 10),
                        enable_planning=agent_data.get("enable_planning", False),
                        enable_reflection=agent_data.get("enable_reflection", False),
                        enable_retrieval=agent_data.get("enable_retrieval", False),
                        max_reflection_attempts=agent_data.get("max_reflection_attempts", 3),
                        max_conversation_messages=agent_data.get("max_conversation_messages", 50),
                        target_conversation_messages=agent_data.get("target_conversation_messages", 30),
                        preserve_recent_turns=agent_data.get("preserve_recent_turns", 10),
                        extra_metadata=agent_data.get("metadata"),
                        created_at=now,
                        updated_at=now,
                        is_active=agent_data.get("is_active", True),
                    )
                    session.add(db_agent)
                    logger.debug(f"Created agent '{db_agent.name}' (ID: {db_agent.agent_id})")

                await session.commit()
                return self._agent_to_data(db_agent)

        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert agent: {e}")
            raise

    async def search_agents(self, query: str, limit: int = 20) -> list[AgentConfig]:
        """Search agents by name or description."""
        try:
            async with self.async_session_factory() as session:
                search_stmt = (
                    select(Agent)
                    .where(
                        and_(
                            Agent.is_active,
                            or_(
                                Agent.name.ilike(f"%{query}%"),
                                Agent.description.ilike(f"%{query}%"),
                            ),
                        )
                    )
                    .order_by(desc(Agent.updated_at))
                    .limit(limit)
                )

                result = await session.execute(search_stmt)
                agents = result.scalars().all()

                return [self._agent_to_data(agent) for agent in agents]

        except SQLAlchemyError as e:
            logger.error(f"Failed to search agents: {e}")
            raise

    async def get_agents_by_capability(self, capability: str, limit: int = 20) -> list[AgentConfig]:
        """Get agents that have a specific capability enabled."""
        try:
            async with self.async_session_factory() as session:
                capability_map = {
                    "planning": Agent.enable_planning,
                    "reflection": Agent.enable_reflection,
                    "retrieval": Agent.enable_retrieval,
                }

                if capability not in capability_map:
                    logger.warning(f"Unknown capability: {capability}")
                    return []

                stmt = (
                    select(Agent)
                    .where(and_(Agent.is_active, capability_map[capability]))
                    .order_by(desc(Agent.updated_at))
                    .limit(limit)
                )

                result = await session.execute(stmt)
                agents = result.scalars().all()

                return [self._agent_to_data(agent) for agent in agents]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get agents by capability {capability}: {e}")
            raise

    async def get_agent_stats(self) -> dict[str, Any]:
        """Get aggregated statistics about agents."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(
                    func.count(Agent.agent_id).label("total_agents"),
                    func.sum(cast(Agent.is_active, Integer)).label("active_agents"),
                    func.sum(cast(Agent.enable_planning, Integer)).label("planning_agents"),
                    func.sum(cast(Agent.enable_reflection, Integer)).label("reflection_agents"),
                    func.sum(cast(Agent.enable_retrieval, Integer)).label("retrieval_agents"),
                    func.avg(Agent.tool_count).label("avg_tool_count"),
                    func.avg(Agent.sub_agent_count).label("avg_sub_agent_count"),
                )

                result = await session.execute(stmt)
                row = result.first()

                if not row:
                    return {}

                return {
                    "total_agents": row.total_agents or 0,
                    "active_agents": row.active_agents or 0,
                    "planning_agents": row.planning_agents or 0,
                    "reflection_agents": row.reflection_agents or 0,
                    "retrieval_agents": row.retrieval_agents or 0,
                    "avg_tool_count": float(row.avg_tool_count or 0),
                    "avg_sub_agent_count": float(row.avg_sub_agent_count or 0),
                }

        except SQLAlchemyError as e:
            logger.error(f"Failed to get agent stats: {e}")
            raise

    # ==========================================================================
    # Tool operations
    # ==========================================================================

    async def create_tool(self, tool_data: dict[str, Any]) -> dict[str, Any]:
        """Create a new tool."""

        try:
            async with self.async_session_factory() as session:
                tool_id = tool_data.get("tool_id") or str(uuid.uuid4())
                now = utc_now_naive()

                db_tool = ToolModel(
                    tool_id=tool_id,
                    created_by_user_id=tool_data.get("created_by_user_id"),  # Auth0 user ID string
                    name=tool_data["name"],
                    description=tool_data.get("description"),
                    function_code=tool_data.get("function_code"),
                    configuration=tool_data.get("configuration"),
                    is_system_tool=tool_data.get("is_system_tool", False),
                    tool_type=tool_data.get("tool_type", "custom"),
                    created_at=now,
                    updated_at=now,
                    is_active=tool_data.get("is_active", True),
                    extra_metadata=tool_data.get("metadata"),
                )
                session.add(db_tool)
                await session.commit()
                logger.info(f"Created tool '{db_tool.name}' (ID: {db_tool.tool_id})")
                return self._tool_to_data(db_tool)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create tool: {e}")
            raise

    async def get_tool(self, tool_id: str) -> dict[str, Any] | None:
        """Get a tool by ID."""
        try:
            async with self.async_session_factory() as session:
                db_tool = await session.get(ToolModel, tool_id)
                return self._tool_to_data(db_tool) if db_tool else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get tool {tool_id}: {e}")
            raise

    async def get_tool_by_name(self, name: str) -> dict[str, Any] | None:
        """Get a tool by name (globally unique)."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(ToolModel).where(
                    and_(
                        ToolModel.name == name,
                        ToolModel.is_active,
                    )
                )
                result = await session.execute(stmt)
                db_tool = result.scalar_one_or_none()
                return self._tool_to_data(db_tool) if db_tool else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get tool by name {name}: {e}")
            raise

    async def update_tool(self, tool_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        """Update a tool."""
        try:
            async with self.async_session_factory() as session:
                db_tool = await session.get(ToolModel, tool_id)
                if not db_tool:
                    return None

                self._apply_updates(
                    db_tool,
                    updates,
                    skip_keys={"tool_id", "created_at"},
                    skip_none=True,
                )

                db_tool.updated_at = utc_now_naive()
                await session.commit()
                logger.info(f"Updated tool '{db_tool.name}' (ID: {tool_id})")
                return self._tool_to_data(db_tool)

        except SQLAlchemyError as e:
            logger.error(f"Failed to update tool {tool_id}: {e}")
            raise

    async def delete_tool(self, tool_id: str) -> bool:
        """Delete a tool."""
        try:
            async with self.async_session_factory() as session:
                db_tool = await session.get(ToolModel, tool_id)
                if not db_tool:
                    return False

                await session.delete(db_tool)
                await session.commit()

                logger.info(f"Deleted tool '{db_tool.name}' (ID: {tool_id})")
                return True

        except SQLAlchemyError as e:
            logger.error(f"Failed to delete tool {tool_id}: {e}")
            raise

    async def list_tools(
        self,
        is_system_tool: bool | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List tools with optional filtering."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(ToolModel).where(ToolModel.is_active)

                if is_system_tool is not None:
                    stmt = stmt.where(ToolModel.is_system_tool == is_system_tool)

                stmt = stmt.order_by(ToolModel.name).limit(limit).offset(offset)
                result = await session.execute(stmt)
                tools = result.scalars().all()

                return [self._tool_to_data(t) for t in tools]

        except SQLAlchemyError as e:
            logger.error(f"Failed to list tools: {e}")
            raise

    async def upsert_tool(self, tool_data: dict[str, Any]) -> dict[str, Any]:
        """
        Insert or update a tool based on tool_id or name (globally unique).

        Args:
            tool_data: Dictionary with tool fields. Must include name.

        Returns:
            The created or updated tool data.
        """
        try:
            async with self.async_session_factory() as session:
                db_tool = None

                # Try to find existing tool by ID first
                if tool_data.get("tool_id"):
                    db_tool = await session.get(ToolModel, tool_data["tool_id"])

                # Try to find by name (globally unique)
                if not db_tool and tool_data.get("name"):
                    stmt = select(ToolModel).where(ToolModel.name == tool_data["name"])
                    result = await session.execute(stmt)
                    db_tool = result.scalar_one_or_none()

                now = utc_now_naive()

                if db_tool:
                    # Update existing tool
                    self._apply_updates(
                        db_tool,
                        tool_data,
                        skip_keys={"tool_id", "created_at"},
                        skip_none=True,
                    )
                    db_tool.updated_at = now
                    logger.info(f"Updated tool '{db_tool.name}' (ID: {db_tool.tool_id})")
                else:
                    # Create new tool

                    tool_id = tool_data.get("tool_id") or str(uuid.uuid4())

                    db_tool = ToolModel(
                        tool_id=tool_id,
                        created_by_user_id=tool_data.get("created_by_user_id"),  # Auth0 user ID string
                        name=tool_data["name"],
                        description=tool_data.get("description"),
                        function_code=tool_data.get("function_code"),
                        configuration=tool_data.get("configuration"),
                        is_system_tool=tool_data.get("is_system_tool", False),
                        tool_type=tool_data.get("tool_type", "custom"),
                        created_at=now,
                        updated_at=now,
                        is_active=tool_data.get("is_active", True),
                        extra_metadata=tool_data.get("metadata"),
                    )
                    session.add(db_tool)
                    logger.info(f"Created tool '{db_tool.name}' (ID: {db_tool.tool_id})")

                await session.commit()
                return self._tool_to_data(db_tool)

        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert tool: {e}")
            raise

    def _tool_to_data(self, db_tool: ToolModel) -> dict[str, Any]:
        """Convert SQLAlchemy ToolModel to data dictionary."""
        return {
            "tool_id": str(db_tool.tool_id),
            "created_by_user_id": db_tool.created_by_user_id,  # Auth0 user ID string
            "name": db_tool.name,
            "description": db_tool.description,
            "function_code": db_tool.function_code,
            "configuration": db_tool.configuration,
            "is_system_tool": db_tool.is_system_tool,
            "tool_type": db_tool.tool_type,
            "created_at": db_tool.created_at,
            "updated_at": db_tool.updated_at,
            "is_active": db_tool.is_active,
            "metadata": db_tool.extra_metadata,
        }

    # ==========================================================================
    # Agent-Tool assignment operations (agent_tools table)
    # ==========================================================================

    async def assign_tool_to_agent(self, agent_id: str, tool_name: str, config: dict[str, Any] | None = None) -> bool:
        """Assign a tool to an agent in the agent_tools junction table."""

        try:
            async with self.async_session_factory() as session:
                # Serialize config to JSON string for asyncpg
                config_json = json.dumps(config or {})
                await session.execute(
                    text("""
                        INSERT INTO agent_tools (agent_id, tool_name, config, is_active)
                        VALUES (:agent_id, :tool_name, CAST(:config AS jsonb), true)
                        ON CONFLICT (agent_id, tool_name) DO UPDATE SET
                            config = COALESCE(CAST(:config AS jsonb), agent_tools.config),
                            is_active = true,
                            updated_at = CURRENT_TIMESTAMP
                    """),
                    {"agent_id": agent_id, "tool_name": tool_name, "config": config_json},
                )
                await session.commit()
                logger.debug(f"Assigned tool '{tool_name}' to agent {agent_id}")
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to assign tool '{tool_name}' to agent {agent_id}: {e}")
            raise

    async def get_agent_tool_names(self, agent_id: str) -> list[str]:
        """Get all tool names assigned to an agent."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text("SELECT tool_name FROM agent_tools WHERE agent_id = :agent_id AND is_active = true"),
                    {"agent_id": agent_id},
                )
                return [row[0] for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get tools for agent {agent_id}: {e}")
            raise

    async def get_agent_tool_configs(self, agent_id: str) -> dict[str, dict[str, Any]]:
        """Get config for all tools assigned to an agent. Returns {tool_name: config_dict}."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text("SELECT tool_name, config FROM agent_tools WHERE agent_id = :agent_id AND is_active = true"),
                    {"agent_id": agent_id},
                )
                configs: dict[str, dict[str, Any]] = {}
                for row in result.fetchall():
                    cfg = row[1]
                    if isinstance(cfg, str):
                        cfg = json.loads(cfg)
                    configs[row[0]] = cfg or {}
                return configs
        except SQLAlchemyError as e:
            logger.error(f"Failed to get tool configs for agent {agent_id}: {e}")
            raise

    async def update_agent_tool_config(self, agent_id: str, tool_name: str, config_patch: dict[str, Any]) -> bool:
        """Merge a config patch into the agent_tools.config JSONB column."""
        try:
            async with self.async_session_factory() as session:
                patch_json = json.dumps(config_patch)
                result = await session.execute(
                    text("""
                        UPDATE agent_tools
                        SET config = COALESCE(config, '{}'::jsonb) || CAST(:patch AS jsonb),
                            updated_at = CURRENT_TIMESTAMP
                        WHERE agent_id = :agent_id AND tool_name = :tool_name AND is_active = true
                    """),
                    {"agent_id": agent_id, "tool_name": tool_name, "patch": patch_json},
                )
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to update config for tool '{tool_name}' on agent {agent_id}: {e}")
            raise

    # ==========================================================================
    # Agent-KB assignment operations (agent_kbs table)
    # ==========================================================================

    async def assign_kb_to_agent(self, agent_id: str, kb_id: str, config: dict[str, Any] | None = None) -> bool:
        """Assign a knowledge base to an agent in the agent_kbs junction table."""

        try:
            async with self.async_session_factory() as session:
                # Serialize config to JSON string for asyncpg
                config_json = json.dumps(config or {})
                await session.execute(
                    text("""
                        INSERT INTO agent_kbs (agent_id, kb_id, config, is_active)
                        VALUES (:agent_id, CAST(:kb_id AS uuid), CAST(:config AS jsonb), true)
                        ON CONFLICT (agent_id, kb_id) DO UPDATE SET
                            config = COALESCE(CAST(:config AS jsonb), agent_kbs.config),
                            is_active = true,
                            updated_at = CURRENT_TIMESTAMP
                    """),
                    {"agent_id": agent_id, "kb_id": kb_id, "config": config_json},
                )
                await session.commit()
                logger.debug(f"Assigned KB '{kb_id}' to agent {agent_id}")
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to assign KB '{kb_id}' to agent {agent_id}: {e}")
            raise

    async def unassign_kb_from_agent(self, agent_id: str, kb_id: str) -> bool:
        """Remove a knowledge base assignment from an agent (sets is_active=false)."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text("""
                        UPDATE agent_kbs
                        SET is_active = false, updated_at = CURRENT_TIMESTAMP
                        WHERE agent_id = :agent_id AND kb_id = CAST(:kb_id AS uuid)
                    """),
                    {"agent_id": agent_id, "kb_id": kb_id},
                )
                await session.commit()
                if result.rowcount > 0:
                    logger.debug(f"Unassigned KB '{kb_id}' from agent {agent_id}")
                    return True
                return False
        except SQLAlchemyError as e:
            logger.error(f"Failed to unassign KB '{kb_id}' from agent {agent_id}: {e}")
            raise

    async def get_agent_kb_ids(self, agent_id: str) -> list[str]:
        """Get all knowledge base IDs assigned to an agent."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text("SELECT kb_id::text FROM agent_kbs WHERE agent_id = :agent_id AND is_active = true"),
                    {"agent_id": agent_id},
                )
                return [row[0] for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get KBs for agent {agent_id}: {e}")
            raise

    # Bulk operations
    async def bulk_create_agents(self, agents: list[AgentConfig]) -> list[AgentConfig]:
        """Create multiple agents in a single transaction."""
        try:
            async with self.async_session_factory() as session:
                db_agents = []
                for agent in agents:
                    db_agent = Agent(
                        agent_id=agent.agent_id,
                        name=agent.name,
                        description=agent.description,
                        icon=agent.icon,
                        icon_type=getattr(agent, "icon_type", "heroicon"),
                        tool_count=agent.tool_count,
                        sub_agent_count=agent.sub_agent_count,
                        llm_config=agent.llm_config,
                        system_prompt=agent.system_prompt,
                        custom_instructions=agent.custom_instructions,
                        additional_context=agent.additional_context,
                        max_turns=agent.max_turns,
                        enable_planning=agent.enable_planning,
                        enable_reflection=agent.enable_reflection,
                        enable_retrieval=agent.enable_retrieval,
                        max_reflection_attempts=agent.max_reflection_attempts,
                        max_conversation_messages=agent.max_conversation_messages,
                        target_conversation_messages=agent.target_conversation_messages,
                        preserve_recent_turns=agent.preserve_recent_turns,
                        extra_metadata=agent.metadata,
                        created_at=agent.created_at,
                        updated_at=agent.updated_at,
                        is_active=agent.is_active,
                    )
                    db_agents.append(db_agent)
                    session.add(db_agent)

                await session.commit()
                return [self._agent_to_data(db_agent) for db_agent in db_agents]

        except SQLAlchemyError as e:
            logger.error(f"Failed to bulk create agents: {e}")
            raise

    # Search and analytics
    async def search_conversations(
        self,
        query: str,
        limit: int = 20,
        user_id: str | None = None,
    ) -> list[ConversationData]:
        """Search conversations by content."""
        try:
            async with self.async_session_factory() as session:
                normalized_user_id = user_id.strip() if isinstance(user_id, str) else None

                tokens = [t for t in query.split() if len(t) >= 2] or [query]
                escaped_tokens = [t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") for t in tokens]
                token_conditions = [
                    or_(
                        Conversation.title.ilike(f"%{t}%"),
                        exists(
                            select(ConversationPart.conversation_id).where(
                                and_(
                                    ConversationPart.conversation_id == Conversation.conversation_id,
                                    ConversationPart.part_type.in_(("user", "agent")),
                                    ConversationPart.content.ilike(f"%{t}%"),
                                )
                            )
                        ),
                    )
                    for t in escaped_tokens
                ]

                conditions = [
                    Conversation.is_active.is_(True),
                    *token_conditions,
                ]
                if normalized_user_id:
                    conditions.append(Conversation.user_id == normalized_user_id)

                matching_ids = select(Conversation.conversation_id).where(and_(*conditions)).distinct()

                search_stmt = (
                    select(Conversation)
                    .where(Conversation.conversation_id.in_(matching_ids))
                    .order_by(desc(Conversation.updated_at))
                    .limit(limit)
                )

                result = await session.execute(search_stmt)
                conversations = result.scalars().all()

                return [self._conversation_to_data(conv) for conv in conversations]

        except SQLAlchemyError as e:
            logger.error(f"Failed to search conversations: {e}")
            raise

    async def get_usage_stats(self, start_date: datetime, end_date: datetime) -> dict[str, Any]:
        """Get usage statistics for a date range."""
        try:
            async with self.async_session_factory() as session:
                # Conversation stats
                conv_stmt = select(func.count(Conversation.conversation_id).label("total_conversations")).where(
                    and_(
                        Conversation.created_at >= start_date,
                        Conversation.created_at <= end_date,
                    )
                )

                # Message stats
                msg_stmt = select(func.count(ConversationPart.part_id).label("total_messages")).where(
                    and_(
                        ConversationPart.part_type.in_(("user", "agent")),
                        ConversationPart.started_at >= start_date,
                        ConversationPart.started_at <= end_date,
                    )
                )

                # Metrics stats
                metrics_stmt = select(
                    func.sum(ExecutionMetric.total_tokens).label("total_tokens"),
                    func.sum(ExecutionMetric.total_cost).label("total_cost"),
                    func.count(ExecutionMetric.metric_id).label("total_executions"),
                ).where(
                    and_(
                        ExecutionMetric.timestamp >= start_date,
                        ExecutionMetric.timestamp <= end_date,
                    )
                )

                conv_result = await session.execute(conv_stmt)
                msg_result = await session.execute(msg_stmt)
                metrics_result = await session.execute(metrics_stmt)

                conv_row = conv_result.first()
                msg_row = msg_result.first()
                metrics_row = metrics_result.first()

                return {
                    "total_conversations": conv_row.total_conversations or 0,
                    "total_messages": msg_row.total_messages or 0,
                    "total_tokens": metrics_row.total_tokens or 0,
                    "total_cost": float(metrics_row.total_cost or 0),
                    "total_executions": metrics_row.total_executions or 0,
                    "start_date": start_date.isoformat(),
                    "end_date": end_date.isoformat(),
                }

        except SQLAlchemyError as e:
            logger.error(f"Failed to get usage stats: {e}")
            raise

    # User settings operations
    async def get_user_settings(self, user_id: str) -> UserSettingsData | None:
        """Get user settings by Auth0 user ID."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(UserSettings).where(UserSettings.user_id == user_id)
                result = await session.execute(stmt)
                db_settings = result.scalar_one_or_none()
                return self._user_settings_to_data(db_settings) if db_settings else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get user settings for {user_id}: {e}")
            raise

    async def upsert_user_settings(self, user_id: str, settings: dict[str, Any]) -> UserSettingsData:
        """Create or update user settings.

        Args:
            user_id: Auth0 user ID string
            settings: Settings dictionary
        """
        try:
            async with self.async_session_factory() as session:
                # Try to get existing settings
                stmt = select(UserSettings).where(UserSettings.user_id == user_id)
                result = await session.execute(stmt)
                db_settings = result.scalar_one_or_none()

                now = utc_now_naive()
                if db_settings:
                    # Update existing
                    db_settings.settings = settings
                    db_settings.updated_at = now
                else:
                    # Create new — set timestamps explicitly; model's default=func.now()
                    # is not reliably fetched via eager_defaults RETURNING (SA #7438).
                    db_settings = UserSettings(
                        user_id=user_id,  # Auth0 user ID string
                        settings=settings,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(db_settings)

                await session.commit()
                return self._user_settings_to_data(db_settings)
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert user settings for {user_id}: {e}")
            raise

    # Prompt config operations
    async def get_prompt_config(self, agent_id: str, user_id: str | None) -> PromptConfigData | None:
        """Get a prompt config row for an agent/user scope."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(PromptConfig).where(PromptConfig.agent_id == agent_id)
                if user_id is None:
                    stmt = stmt.where(PromptConfig.user_id.is_(None))
                else:
                    stmt = stmt.where(PromptConfig.user_id == user_id)
                result = await session.execute(stmt)
                db_config = result.scalar_one_or_none()
                return self._prompt_config_to_data(db_config) if db_config else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get prompt config for agent_id={agent_id} user_id={user_id}: {e}")
            raise

    async def list_prompt_configs_for_user(self, user_id: str) -> list[PromptConfigData]:
        """List user-specific prompt configs."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(PromptConfig).where(PromptConfig.user_id == user_id)
                result = await session.execute(stmt)
                return [self._prompt_config_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list prompt configs for user_id={user_id}: {e}")
            raise

    async def list_prompt_default_configs(self) -> list[PromptConfigData]:
        """List tenant-default prompt configs."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(PromptConfig).where(PromptConfig.user_id.is_(None))
                result = await session.execute(stmt)
                return [self._prompt_config_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list tenant-default prompt configs: {e}")
            raise

    async def upsert_prompt_config(
        self,
        *,
        agent_id: str,
        user_id: str | None,
        block_ids: list[str],
        custom_instructions: str | None,
        created_by_user_id: str | None,
    ) -> PromptConfigData:
        """Create or update a prompt config row."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(PromptConfig).where(PromptConfig.agent_id == agent_id)
                if user_id is None:
                    stmt = stmt.where(PromptConfig.user_id.is_(None))
                else:
                    stmt = stmt.where(PromptConfig.user_id == user_id)
                result = await session.execute(stmt)
                db_config = result.scalar_one_or_none()

                now = utc_now_naive()
                if db_config:
                    db_config.block_ids = block_ids
                    db_config.custom_instructions = custom_instructions
                    db_config.created_by_user_id = created_by_user_id
                    db_config.updated_at = now
                else:
                    # Set timestamps explicitly; model's default=func.now() is not
                    # reliably fetched via eager_defaults RETURNING (SA #7438).
                    db_config = PromptConfig(
                        agent_id=agent_id,
                        user_id=user_id,
                        block_ids=block_ids,
                        custom_instructions=custom_instructions,
                        created_by_user_id=created_by_user_id,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(db_config)

                await session.commit()
                return self._prompt_config_to_data(db_config)
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert prompt config for agent_id={agent_id} user_id={user_id}: {e}")
            raise

    async def delete_prompt_config(self, agent_id: str, user_id: str | None) -> bool:
        """Delete a prompt config row for an agent/user scope."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(PromptConfig).where(PromptConfig.agent_id == agent_id)
                if user_id is None:
                    stmt = stmt.where(PromptConfig.user_id.is_(None))
                else:
                    stmt = stmt.where(PromptConfig.user_id == user_id)
                result = await session.execute(stmt)
                db_config = result.scalar_one_or_none()
                if db_config is None:
                    return False
                await session.delete(db_config)
                await session.commit()
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete prompt config for agent_id={agent_id} user_id={user_id}: {e}")
            raise

    # Access control operations
    async def verify_conversation_access(self, conversation_id: str, user_id: str | None = None) -> bool:
        """Verify the conversation exists within this tenant's database.

        Tenant scoping is enforced by the per-tenant DB connection; we no
        longer filter by the viewer's user_id. The `user_id` parameter is
        accepted for backward compatibility with existing call sites and is
        logged on failure for audit, but does not restrict access. Any
        authenticated tenant member holding the conversation id can load it
        (owner + trigger-firer still get it in their listings via
        list_conversations).
        """
        try:
            async with self.async_session_factory() as session:
                stmt = select(Conversation).where(Conversation.conversation_id == conversation_id)
                result = await session.execute(stmt)
                return result.scalar_one_or_none() is not None
        except SQLAlchemyError as e:
            logger.error(
                "Failed to verify conversation access conversation_id=%s user_id=%s error=%s",
                conversation_id,
                user_id,
                e,
            )
            raise

    # Helper methods to convert SQLAlchemy models to data classes
    def _conversation_to_data(self, db_conversation: Conversation) -> ConversationData:
        """Convert SQLAlchemy Conversation to ConversationData."""
        return ConversationData(
            conversation_id=db_conversation.conversation_id,
            user_id=db_conversation.user_id,  # Auth0 user ID string
            title=db_conversation.title,
            agent_id=db_conversation.agent_id,
            agent_config=db_conversation.agent_config,
            metadata=db_conversation.extra_metadata,
            created_at=db_conversation.created_at,
            updated_at=db_conversation.updated_at,
            is_active=db_conversation.is_active,
        )

    def _execution_metric_to_data(self, db_metric: ExecutionMetric) -> ExecutionMetricData:
        """Convert SQLAlchemy ExecutionMetric to ExecutionMetricData."""
        return ExecutionMetricData(
            metric_id=db_metric.metric_id,
            call_id=db_metric.call_id,
            conversation_id=db_metric.conversation_id,
            execution_type=ExecutionType(db_metric.execution_type),
            total_tokens=db_metric.total_tokens,
            input_tokens=db_metric.input_tokens,
            output_tokens=db_metric.output_tokens,
            total_cost=db_metric.total_cost,
            llm_calls=db_metric.llm_calls,
            models_used=db_metric.models_used or [],
            duration_ms=db_metric.duration_ms,
            success=db_metric.success,
            error_type=db_metric.error_type,
            error_message=db_metric.error_message,
            custom_metrics=db_metric.custom_metrics,
            timestamp=db_metric.timestamp,
        )

    def _attachment_to_data(self, db_attachment: Attachment) -> AttachmentData:
        """Convert SQLAlchemy Attachment to AttachmentData."""
        return AttachmentData(
            attachment_id=db_attachment.attachment_id,
            conversation_id=db_attachment.conversation_id,
            part_id=db_attachment.part_id,
            filename=db_attachment.filename,
            file_type=db_attachment.file_type,
            file_size=db_attachment.file_size,
            content_type=db_attachment.content_type,
            file_path=db_attachment.file_path,
            metadata=db_attachment.extra_metadata,
            uploaded_at=db_attachment.uploaded_at,
        )

    def _agent_to_data(self, db_agent: Agent) -> AgentConfig:
        """Convert SQLAlchemy Agent to AgentConfig."""
        metadata = db_agent.extra_metadata or {}

        return AgentConfig(
            agent_id=db_agent.agent_id,
            name=db_agent.name,
            description=db_agent.description,
            icon=db_agent.icon,
            icon_type=getattr(db_agent, "icon_type", "heroicon"),
            created_by_user_id=db_agent.created_by_user_id,  # Auth0 user ID string
            implementation_type=getattr(db_agent, "implementation_type", "system"),
            tool_count=db_agent.tool_count,
            sub_agent_count=db_agent.sub_agent_count,
            llm_config=db_agent.llm_config or {},
            system_prompt=db_agent.system_prompt,
            custom_instructions=db_agent.custom_instructions,
            additional_context=db_agent.additional_context,
            max_turns=db_agent.max_turns,
            enable_planning=db_agent.enable_planning,
            enable_reflection=db_agent.enable_reflection,
            enable_retrieval=db_agent.enable_retrieval,
            max_reflection_attempts=db_agent.max_reflection_attempts,
            knowledge_bases=None,
            max_conversation_messages=db_agent.max_conversation_messages,
            target_conversation_messages=db_agent.target_conversation_messages,
            preserve_recent_turns=db_agent.preserve_recent_turns,
            metadata=metadata,
            created_at=db_agent.created_at,
            updated_at=db_agent.updated_at,
            is_active=db_agent.is_active,
        )

    def _user_settings_to_data(self, db_settings: UserSettings) -> UserSettingsData:
        """Convert SQLAlchemy UserSettings to UserSettingsData."""
        return UserSettingsData(
            id=str(db_settings.id),
            user_id=db_settings.user_id,  # Auth0 user ID string
            settings=db_settings.settings,
            created_at=db_settings.created_at,
            updated_at=db_settings.updated_at,
        )

    def _prompt_config_to_data(self, db_config: PromptConfig) -> PromptConfigData:
        """Convert SQLAlchemy PromptConfig to PromptConfigData."""
        return PromptConfigData(
            id=str(db_config.id),
            agent_id=db_config.agent_id,
            user_id=db_config.user_id,
            block_ids=list(db_config.block_ids or []),
            custom_instructions=db_config.custom_instructions,
            created_by_user_id=db_config.created_by_user_id,
            created_at=db_config.created_at,
            updated_at=db_config.updated_at,
        )

    # Memory block operations

    async def get_memory_block(
        self, owner_user_id: str, subject_type: str, subject_id: str, block_type: str
    ) -> MemoryBlockData | None:
        """Get a memory block by its composite key."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(MemoryBlock).where(
                    MemoryBlock.owner_user_id == owner_user_id,
                    MemoryBlock.subject_type == subject_type,
                    MemoryBlock.subject_id == subject_id,
                    MemoryBlock.block_type == block_type,
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                return self._memory_block_to_data(row) if row else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get memory block for {owner_user_id}/{subject_type}/{block_type}: {e}")
            raise

    async def upsert_memory_block(
        self, owner_user_id: str, subject_type: str, subject_id: str, block_type: str, content: str
    ) -> MemoryBlockData:
        """Create or update a memory block."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(MemoryBlock).where(
                    MemoryBlock.owner_user_id == owner_user_id,
                    MemoryBlock.subject_type == subject_type,
                    MemoryBlock.subject_id == subject_id,
                    MemoryBlock.block_type == block_type,
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()

                now = utc_now_naive()
                if row:
                    row.content = content
                    row.updated_at = now
                else:
                    # Set timestamps explicitly; model's default=func.now() is not
                    # reliably fetched via eager_defaults RETURNING (SA #7438).
                    row = MemoryBlock(
                        owner_user_id=owner_user_id,
                        subject_type=subject_type,
                        subject_id=subject_id,
                        block_type=block_type,
                        content=content,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(row)

                await session.commit()
                return self._memory_block_to_data(row)
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert memory block for {owner_user_id}/{subject_type}/{block_type}: {e}")
            raise

    async def list_memory_blocks(self, owner_user_id: str, subject_type: str | None = None) -> list[MemoryBlockData]:
        """List all memory blocks for a user, optionally filtered by subject_type."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(MemoryBlock).where(MemoryBlock.owner_user_id == owner_user_id)
                if subject_type:
                    stmt = stmt.where(MemoryBlock.subject_type == subject_type)
                result = await session.execute(stmt)
                return [self._memory_block_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list memory blocks for {owner_user_id}: {e}")
            raise

    async def delete_memory_block(
        self, owner_user_id: str, subject_type: str, subject_id: str, block_type: str
    ) -> bool:
        """Delete a memory block. Returns True if a row was deleted."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(MemoryBlock).where(
                    MemoryBlock.owner_user_id == owner_user_id,
                    MemoryBlock.subject_type == subject_type,
                    MemoryBlock.subject_id == subject_id,
                    MemoryBlock.block_type == block_type,
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                if not row:
                    return False
                await session.delete(row)
                await session.commit()
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete memory block for {owner_user_id}/{subject_type}/{block_type}: {e}")
            raise

    def _memory_block_to_data(self, row: MemoryBlock) -> MemoryBlockData:
        return MemoryBlockData(
            id=str(row.id),
            subject_type=row.subject_type,
            subject_id=row.subject_id,
            block_type=row.block_type,
            content=row.content,
            owner_user_id=row.owner_user_id,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
