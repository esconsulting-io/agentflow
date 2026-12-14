# pyright: reportCallIssue=false, reportArgumentType=false
"""
PostgreSQL database implementation.

This module provides the concrete implementation for PostgreSQL database operations.

With the database-per-tenant architecture,
each tenant gets their own PostgreSQL database. This means:
- No tenant_id filtering needed (the database IS the tenant)
- User identity comes from Auth0 JWT (stored as auth0_user_id string)
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any, cast as typing_cast

from sqlalchemy import (
    and_,
    cast,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker as sessionmaker, create_async_engine

from framework.database._agent_catalog_mixin import _AgentCatalogMixin
from framework.database._conversation_parts_mixin import _ConversationPartsMixin, _fence_root_turn
from framework.database.agent_mapping import agent_model_to_config
from framework.database.asyncpg_dialect import pooled_asyncpg_url
from framework.database.base import (
    CONVERSATION_PART_STATUSES,
    SYSTEM_EVENT_PART_TYPE,
    ArtifactData,
    ArtifactDraftData,
    ConversationContextRefData,
    ConversationData,
    ConversationMarkerData,
    DatabaseConfig,
    asyncpg_pgbouncer_connect_args,
    with_pgbouncer_dialect_args,
)
from framework.database.connection_metrics import install_connection_metrics
from framework.database.conversation_read_store import ConversationReadStore
from framework.database.conversation_stream_notifications import (
    notify_conversation_stream_changed,
)
from framework.database.migration_models import (
    Agent,
    ArtifactInstance,
    Conversation,
    ConversationContextRef,
    ConversationMarker,
    ConversationPart,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import session_scope, write_scope

logger = get_logger()


class PostgreSQLDatabase(
    _AgentCatalogMixin,
    _ConversationPartsMixin,
):
    """PostgreSQL database implementation."""

    def __init__(self, config: DatabaseConfig):
        self.config = config
        self.engine: AsyncEngine | None = None
        self._async_session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None

    @property
    def async_session_factory(self) -> Callable[[], AbstractAsyncContextManager[AsyncSession]]:
        """Session factory — raises if database not initialized."""
        if self._async_session_factory is None:
            raise RuntimeError("Database not initialized — call initialize() first")
        return self._async_session_factory

    def install_session_factory(self, factory: Callable[[], AbstractAsyncContextManager[AsyncSession]]) -> None:
        """Install a call-compatible managed session factory owned by the tenant registry."""
        self._async_session_factory = factory

    async def initialize(self) -> None:
        """Initialize the PostgreSQL connection and schema."""
        engine: AsyncEngine | None = None
        try:
            engine = create_async_engine(
                pooled_asyncpg_url(
                    with_pgbouncer_dialect_args(self.config.connection_string, self.config.pgbouncer_mode)
                ),
                pool_size=self.config.pool_size,
                max_overflow=self.config.max_overflow,
                pool_timeout=self.config.pool_timeout,
                pool_recycle=self.config.pool_recycle,
                pool_pre_ping=self.config.pool_pre_ping,
                pool_use_lifo=self.config.pool_use_lifo,
                echo=self.config.echo,
                hide_parameters=True,  # ERR-4: row values stay out of exception text and logs.
                connect_args={
                    **asyncpg_pgbouncer_connect_args(self.config.pgbouncer_mode),
                    "server_settings": {"timezone": "UTC"},
                },
            )

            session_factory = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
            self.engine = engine
            self._async_session_factory = session_factory

            pool_id = install_connection_metrics(
                engine.sync_engine,
                pool_settings={
                    "retained_size": self.config.pool_size,
                    "max_overflow": self.config.max_overflow,
                    "timeout_seconds": self.config.pool_timeout,
                    "recycle_seconds": self.config.pool_recycle,
                    "pre_ping": self.config.pool_pre_ping,
                    "lifo": self.config.pool_use_lifo,
                    "pgbouncer_mode": self.config.pgbouncer_mode,
                },
            )

            # Tables come from Alembic migrations only, never SQLAlchemy auto-creation, so the two cannot conflict.

            logger.info(
                "PostgreSQL database initialized successfully "
                f"(pool_size={self.config.pool_size}, max_overflow={self.config.max_overflow}, "
                f"pool_timeout={self.config.pool_timeout}, pool_recycle={self.config.pool_recycle}, "
                f"pool_pre_ping={self.config.pool_pre_ping}, pool_use_lifo={self.config.pool_use_lifo}, "
                f"pgbouncer_mode={self.config.pgbouncer_mode})",
                event="database.pool.initialized",
                data={"pool_id": pool_id},
            )

        except Exception as e:
            if engine is not None:
                await engine.dispose()
                self.engine = None
                self._async_session_factory = None
            e.add_note("Failed to initialize PostgreSQL database")
            raise

    async def close(self) -> None:
        """Close the database connection."""
        if self.engine:
            await self.engine.dispose()
            self.engine = None
            self._async_session_factory = None
            logger.info("PostgreSQL database connection closed")

    async def health_check(self) -> bool:
        """Check if the database is healthy and reachable."""
        try:
            async with session_scope(self, None) as session:
                result = await session.execute(text("SELECT 1"))
                return result.scalar() == 1
        except (ConnectionError, RuntimeError, OSError, SQLAlchemyError) as e:
            logger.warning("Database health check failed", event="database.health_check.failed", data={"error": str(e)})
            return False

    # SQLAlchemy reserves ``metadata``: ORM models store it as ``extra_metadata``, and this map translates.
    _FIELD_TO_COLUMN: dict[str, str] = {"metadata": "extra_metadata"}

    def _apply_updates(
        self,
        db_obj: Any,
        updates: Mapping[str, object],
        *,
        skip_keys: set[str] | None = None,
        skip_none: bool = False,
        allow_none_keys: set[str] | None = None,
    ) -> None:
        """Apply a dict of updates to a SQLAlchemy model, mapping field names to column names."""
        allowed_none = allow_none_keys or set()
        for key, value in updates.items():
            if skip_keys and key in skip_keys:
                continue
            if skip_none and value is None and key not in allowed_none:
                continue
            column = self._FIELD_TO_COLUMN.get(key, key)
            if not hasattr(db_obj, column):
                raise ValueError(f"Unknown update field {key!r} for {type(db_obj).__name__}")
            setattr(db_obj, column, value)

    @staticmethod
    def _conversation_part_update_value(key: str, value: Any) -> Any:
        if key in {"display_metadata", "extra_metadata"} and not isinstance(value, dict):
            raise ValueError(f"Conversation part {key} must be a JSON object")
        if key in {"completed_at", "started_at"} and value is not None and not isinstance(value, datetime):
            raise ValueError(f"Conversation part {key} must be a datetime")
        if key == "seq" and type(value) is not int:
            raise ValueError("Conversation part seq must be an int")
        if key == "duration_ms" and value is not None and type(value) is not int:
            raise ValueError("Conversation part duration_ms must be an int")
        if key == "status" and value is not None and value not in CONVERSATION_PART_STATUSES:
            raise ValueError(f"Unsupported conversation part status: {value!r}")
        return value

    async def update_conversation(
        self, conversation_id: str, updates: Mapping[str, object], *, session: AsyncSession | None = None
    ) -> ConversationData | None:
        """Update a conversation. A caller-supplied session owns the commit, and with it the stream wake."""
        try:
            async with write_scope(self, session) as scoped:
                await _fence_root_turn(scoped, conversation_id)
                db_conversation = await scoped.get(Conversation, conversation_id)
                if not db_conversation:
                    return None

                if "title" in updates:
                    # Every ordinary title mutation is a manual rename. Generated writes use the fenced title store.
                    from framework.services.conversation_title_store import TITLE_STATE_KEY, TitleState

                    state = TitleState(mode="manual")
                    metadata = (
                        cast(updates["metadata"], JSONB) if "metadata" in updates else Conversation.extra_metadata
                    )
                    updates = {
                        **updates,
                        "metadata": metadata.op("||")(cast({TITLE_STATE_KEY: state.model_dump()}, JSONB)),
                    }
                self._apply_updates(db_conversation, updates)
                db_conversation.updated_at = utc_now_aware()
                await scoped.flush()
                await scoped.refresh(db_conversation)  # an archive writes archived_at as a SQL expression
                has_busy = await ConversationReadStore(self).conversation_has_active_agent_run(scoped, conversation_id)
            if session is None:
                await notify_conversation_stream_changed(conversation_id)
            return self._conversation_to_data(db_conversation, has_active_generation=has_busy)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to update conversation {conversation_id}")
            raise

    async def reserve_conversation_part_seq_block(
        self,
        conversation_id: str,
        block_size: int,
        *,
        session: AsyncSession | None = None,
    ) -> int:
        """Atomically reserve a contiguous seq block for a conversation."""
        self._validate_conversation_part_seq_block_size(block_size)

        try:
            if session is not None:  # joined: the caller's transaction need not be open yet
                return await self._reserve_conversation_part_seq_block_in_session(
                    session, conversation_id=conversation_id, block_size=block_size
                )
            async with write_scope(self, None) as owned:
                return await self._reserve_conversation_part_seq_block_in_session(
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
            async with write_scope(self, session) as session:
                result = await session.execute(stmt, {"conversation_id": conversation_id})
                row = result.first()
                if row is None:
                    raise ValueError(f"Conversation not found: {conversation_id}")
                return int(row.next_conversation_part_seq)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to repair seq counter for conversation {conversation_id}")
            raise

    async def _upsert_system_event_parts(
        self,
        session: AsyncSession,
        *,
        conversation_id: str,
        system_events: Sequence[dict[str, Any]],
    ) -> None:
        for event_payload in system_events:
            part_id = event_payload.get("part_id")
            content = event_payload.get("content")
            extra_metadata = event_payload.get("extra_metadata")
            if not isinstance(part_id, str) or not part_id:
                raise ValueError("Artifact system event payload requires non-empty part_id")
            if not isinstance(content, str):
                raise ValueError("Artifact system event payload requires string content")
            if not isinstance(extra_metadata, dict):
                raise ValueError("Artifact system event payload requires object extra_metadata")

            now = utc_now_aware()
            db_part = await session.get(ConversationPart, part_id)
            if db_part is not None:
                db_part_conversation_id = typing_cast(str, db_part.conversation_id)
                db_part_type = typing_cast(str, db_part.part_type)
                if db_part_conversation_id != conversation_id:
                    raise ValueError(
                        f"System event part {part_id} belongs to conversation {db_part_conversation_id}, "
                        f"not {conversation_id}"
                    )
                if db_part_type != SYSTEM_EVENT_PART_TYPE:
                    raise ValueError(f"Conversation part {part_id} is not a system_event part")
                current_content = typing_cast(str | None, db_part.content)
                current_extra_metadata = typing_cast(dict[str, Any] | None, db_part.extra_metadata)
                if current_content == content and current_extra_metadata == extra_metadata:
                    continue
                db_part.content = content
                db_part.extra_metadata = extra_metadata
                db_part.completed_at = now
                await session.execute(
                    text(
                        "UPDATE conversations "
                        "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamptz), :now), "
                        "    replay_version = replay_version + 1, "
                        "    structural_version = structural_version + 1 "
                        "WHERE id = :conversation_id"
                    ),
                    {"now": now, "conversation_id": conversation_id},
                )
                continue

            reserved_seq = await self._reserve_conversation_part_seq_block_in_session(
                session,
                conversation_id=conversation_id,
                block_size=1,
            )

            upsert_stmt = (
                pg_insert(ConversationPart)
                .values(
                    id=part_id,
                    conversation_id=conversation_id,
                    part_type=SYSTEM_EVENT_PART_TYPE,
                    seq=reserved_seq,
                    content=content,
                    extra_metadata=extra_metadata,
                    started_at=now,
                    completed_at=now,
                )
                .on_conflict_do_update(
                    index_elements=[ConversationPart.id],
                    set_={
                        "content": content,
                        "extra_metadata": extra_metadata,
                        "completed_at": now,
                    },
                    where=and_(
                        ConversationPart.conversation_id == conversation_id,
                        ConversationPart.part_type == SYSTEM_EVENT_PART_TYPE,
                    ),
                )
                .returning(ConversationPart.id)
            )
            upsert_result = await session.execute(upsert_stmt)
            if upsert_result.first() is None:
                db_part = await session.get(ConversationPart, part_id)
                if db_part is None:
                    raise ValueError(f"System event part {part_id} could not be upserted")
                db_part_conversation_id = typing_cast(str, db_part.conversation_id)
                if db_part_conversation_id != conversation_id:
                    raise ValueError(
                        f"System event part {part_id} belongs to conversation {db_part_conversation_id}, "
                        f"not {conversation_id}"
                    )
                raise ValueError(f"Conversation part {part_id} is not a system_event part")

            structural_clause = (
                ", structural_version = structural_version + 1"
                if extra_metadata.get("trigger_type") == "history_compaction"
                else ""
            )
            await session.execute(
                text(
                    "UPDATE conversations "  # noqa: S608  # QRY-5[literal-fragment]: structural_clause is '' or the literal structural_version bump
                    "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamptz), :now), "
                    "    replay_version = replay_version + 1, "
                    "    append_seq = append_seq + 1"
                    f"{structural_clause} "
                    "WHERE id = :conversation_id"
                ),
                {"now": now, "conversation_id": conversation_id},
            )

    def _artifact_to_data(self, db_artifact: ArtifactInstance) -> ArtifactData:
        return ArtifactData(
            id=db_artifact.id,
            conversation_id=db_artifact.conversation_id,
            artifact_type=db_artifact.artifact_type,
            content=db_artifact.content,
            state=db_artifact.state,
            created_by_part_id=db_artifact.created_by_part_id,
            updated_by_part_id=db_artifact.updated_by_part_id,
            created_at=db_artifact.created_at,
            updated_at=db_artifact.updated_at,
            draft=(
                ArtifactDraftData(
                    owner_call_id=db_artifact.draft_owner_call_id,
                    publisher_call_id=db_artifact.draft_publisher_call_id,
                    of_artifact_id=db_artifact.draft_of_artifact_id,
                    base_content_hash=db_artifact.draft_base_content_hash,
                )
                if db_artifact.draft_owner_call_id is not None
                else None
            ),
        )

    # Helper methods to convert SQLAlchemy models to data classes
    def _conversation_to_data(
        self,
        db_conversation: Conversation,
        *,
        has_active_generation: bool = False,
        message_count: int | None = None,
        attention_status: str | None = None,
        active_goal_attention_since: datetime | None = None,
        last_read_at: datetime | None = None,
        access_level: str | None = None,
        has_positive_feedback: bool = False,
        has_negative_feedback: bool = False,
        latest_run_status: str | None = None,
    ) -> ConversationData:
        return ConversationData(
            id=db_conversation.id,
            owner_user_id=db_conversation.owner_user_id,
            title=db_conversation.title,
            agent_id=db_conversation.agent_id,
            metadata=db_conversation.extra_metadata,
            origin_type=db_conversation.origin_type,
            origin_id=db_conversation.origin_id,
            origin_metadata=db_conversation.origin_metadata,
            scope_partition_key=db_conversation.scope_partition_key,
            creation_scope=db_conversation.creation_scope,
            last_read_at=last_read_at,
            last_message_at=db_conversation.last_message_at,
            created_at=db_conversation.created_at,
            updated_at=db_conversation.updated_at,
            archived_at=db_conversation.archived_at,
            replay_version=db_conversation.replay_version,
            append_seq=db_conversation.append_seq,
            structural_version=db_conversation.structural_version,
            has_active_generation=has_active_generation,
            message_count=message_count,
            attention_status=attention_status,
            active_goal_attention_since=active_goal_attention_since,
            access_level=access_level,
            has_positive_feedback=has_positive_feedback,
            has_negative_feedback=has_negative_feedback,
            latest_run_status=latest_run_status,
        )

    @staticmethod
    def _conversation_context_ref_to_data(db_ref: ConversationContextRef) -> ConversationContextRefData:
        return ConversationContextRefData(
            id=db_ref.id,
            conversation_id=db_ref.conversation_id,
            ref_system=db_ref.ref_system,
            ref_type=db_ref.ref_type,
            ref_id=db_ref.ref_id,
            relationship=db_ref.relationship,
            label=db_ref.label,
            metadata=db_ref.extra_metadata,
            created_at=db_ref.created_at,
            updated_at=db_ref.updated_at,
        )

    def _conversation_marker_to_data(self, db_marker: ConversationMarker) -> ConversationMarkerData:
        return ConversationMarkerData(
            id=db_marker.id,
            conversation_id=db_marker.conversation_id,
            user_id=db_marker.user_id,
            kind=db_marker.kind,
            state=db_marker.state,
            source_type=db_marker.source_type,
            source_id=db_marker.source_id,
            value=db_marker.value,
            created_at=db_marker.created_at,
            updated_at=db_marker.updated_at,
            resolved_at=db_marker.resolved_at,
        )

    def _agent_to_data(self, db_agent: Agent) -> AgentConfig:
        return agent_model_to_config(db_agent)
