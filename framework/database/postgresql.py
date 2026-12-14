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

from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timezone
import json
from typing import Any, cast as typing_cast
import uuid

from sqlalchemy import (
    CursorResult,
    Select,
    and_,
    cast,
    delete,
    desc,
    exists,
    func,
    insert,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker as sessionmaker, create_async_engine
from sqlalchemy.orm.attributes import flag_modified

from framework.artifacts.json_contract import canonical_json_hash, json_values_equal
from framework.artifacts.specs import normalize_artifact_state
from framework.database._agent_catalog_mixin import _AgentCatalogMixin
from framework.database._catalog_mixin import _ContentCatalogMixin
from framework.database._conversation_parts_mixin import _ConversationPartsMixin, _fence_root_turn
from framework.database.agent_mapping import agent_model_to_config
from framework.database.asyncpg_dialect import pooled_asyncpg_url
from framework.database.base import (
    CONVERSATION_ATTENTION_PRIORITIES,
    CONVERSATION_GRANT_ACCESS_ORDER,
    CONVERSATION_OWNER_GRANT_SOURCE,
    CONVERSATION_PART_STATUSES,
    SYSTEM_EVENT_PART_TYPE,
    ApprovalArtifactPersistenceProjection,
    ArtifactCatalogChangedError,
    ArtifactContentConflict,
    ArtifactData,
    ArtifactDraftData,
    ArtifactPersistenceProjection,
    ArtifactReviewMarkerProjection,
    ArtifactReviewMarkerProjector,
    ConversationContextRefData,
    ConversationData,
    ConversationGrantData,
    ConversationHistoryCursor,
    ConversationMarkerData,
    DatabaseConfig,
    asyncpg_pgbouncer_connect_args,
    dedupe_conversation_context_refs,
    validate_conversation_grant_source,
    validate_conversation_grant_values,
    with_pgbouncer_dialect_args,
)
from framework.database.connection_metrics import install_connection_metrics
from framework.database.conversation_grant_store import ConversationGrantStore, conversation_grant_id
from framework.database.conversation_pages import ConversationPagePosition
from framework.database.conversation_read_store import ConversationReadStore
from framework.database.conversation_stream_notifications import (
    notify_conversation_stream_changed,
    notify_conversation_streams_changed,
)
from framework.database.legacy_offset import with_legacy_offset
from framework.database.migration_models import (
    Agent,
    ApprovalDispatchWait,
    ArtifactInstance,
    BatchJob,
    Conversation,
    ConversationContextRef,
    ConversationGrant,
    ConversationMarker,
    ConversationPart,
    ConversationRun,
    ForegroundApprovalCheckpoint,
    GoalRun,
)
from framework.exceptions import ArtifactActionEventLimitError, OptimisticLockError
from framework.goals.conversation_markers import (
    ATTENTION_REMINDERS_METADATA_KEY,
    GOAL_MARKER_SOURCE_TYPE,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.models.approval_models import ApprovalStatus
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import session_scope, write_scope
from framework.utils.json_types import JsonObject

logger = get_logger()


class PostgreSQLDatabase(
    _AgentCatalogMixin,
    _ContentCatalogMixin,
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

    @staticmethod
    def _context_ref_id(
        conversation_id: str,
        ref_system: str,
        ref_type: str,
        ref_id: str,
        relationship: str,
    ) -> str:
        key = f"{conversation_id}:{ref_system}:{ref_type}:{ref_id}:{relationship}"
        return f"ccr_{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:24]}"

    # Conversation operations
    async def create_conversation(
        self, conversation: ConversationData, *, session: AsyncSession | None = None
    ) -> ConversationData:
        """Create a new conversation."""
        owns_session = session is None
        try:
            async with session_scope(self, session) as session:
                db_conversation = Conversation(
                    id=conversation.id,
                    owner_user_id=conversation.owner_user_id,
                    title=conversation.title,
                    agent_id=conversation.agent_id,
                    extra_metadata=conversation.metadata,
                    origin_type=conversation.origin_type,
                    origin_id=conversation.origin_id,
                    origin_metadata=conversation.origin_metadata,
                    scope_partition_key=conversation.scope_partition_key,
                    creation_scope=conversation.creation_scope.model_dump(mode="json")
                    if conversation.creation_scope is not None
                    else None,
                    created_at=conversation.created_at,
                    updated_at=conversation.updated_at,
                    archived_at=conversation.archived_at,
                    replay_version=conversation.replay_version,
                )
                session.add(db_conversation)
                now = conversation.created_at
                grants = list(conversation.access_grants)
                if conversation.owner_user_id:
                    grants.insert(
                        0,
                        ConversationGrantData(
                            conversation_id=conversation.id,
                            grantee_type="user",
                            grantee_id=conversation.owner_user_id,
                            access_level="owner",
                            grant_source=CONVERSATION_OWNER_GRANT_SOURCE,
                            granted_by_user_id=conversation.owner_user_id,
                        ),
                    )
                deduped_grants: dict[tuple[str, str], tuple[ConversationGrantData, str, str, str, str | None]] = {}
                for grant in grants:
                    grant_source = validate_conversation_grant_source(grant.grant_source)
                    is_owner_grant = (
                        grant_source == CONVERSATION_OWNER_GRANT_SOURCE
                        and grant.grantee_type == "user"
                        and grant.grantee_id == conversation.owner_user_id
                    )
                    grantee_type, grantee_id, access_level = validate_conversation_grant_values(
                        grant.grantee_type,
                        grant.grantee_id,
                        grant.access_level,
                        allow_owner_grant=is_owner_grant,
                    )
                    grant_key = (grantee_type, grantee_id)
                    existing = deduped_grants.get(grant_key)
                    if (
                        existing
                        and CONVERSATION_GRANT_ACCESS_ORDER[existing[3]]
                        >= CONVERSATION_GRANT_ACCESS_ORDER[access_level]
                    ):
                        continue
                    deduped_grants[grant_key] = (grant, grantee_type, grantee_id, access_level, grant_source)
                for grant, grantee_type, grantee_id, access_level, grant_source in deduped_grants.values():
                    session.add(
                        ConversationGrant(
                            id=grant.id or conversation_grant_id(conversation.id, grantee_type, grantee_id),
                            conversation_id=conversation.id,
                            grantee_type=grantee_type,
                            grantee_id=grantee_id,
                            access_level=access_level,
                            grant_source=grant_source,
                            granted_by_user_id=grant.granted_by_user_id,
                            created_at=grant.created_at or now,
                            updated_at=grant.updated_at or now,
                            revoked_at=grant.revoked_at,
                        )
                    )
                for ref in dedupe_conversation_context_refs(conversation.context_refs):
                    relationship = ref.relationship
                    session.add(
                        ConversationContextRef(
                            id=ref.id
                            or self._context_ref_id(
                                conversation.id,
                                ref.ref_system,
                                ref.ref_type,
                                ref.ref_id,
                                relationship,
                            ),
                            conversation_id=conversation.id,
                            ref_system=ref.ref_system,
                            ref_type=ref.ref_type,
                            ref_id=ref.ref_id,
                            relationship=relationship,
                            label=ref.label,
                            extra_metadata=ref.metadata,
                            created_at=ref.created_at or now,
                            updated_at=ref.updated_at or now,
                        )
                    )
                from framework.context.tool_context import get_auth_principal
                from framework.identity.display import authenticated_profile_observation, record_profiles

                principal = get_auth_principal()
                if principal is not None and principal.user_id == conversation.owner_user_id:
                    observation = authenticated_profile_observation(
                        principal,
                        partition_key=conversation.scope_partition_key,
                        observed_at=datetime.now(timezone.utc),
                    )
                    if observation is not None:
                        await record_profiles(session, [observation])
                if owns_session:
                    await session.commit()
                else:
                    await session.flush()
                return self._conversation_to_data(db_conversation)

        except SQLAlchemyError as e:
            e.add_note(f"Failed to create conversation {conversation.id}")
            raise

    async def get_conversation_history_cursor(
        self,
        conversation_id: str,
        *,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> ConversationHistoryCursor | None:
        """Read replay freshness with one scoped point query and no UI summaries."""
        statement = select(Conversation.structural_version, Conversation.append_seq).where(
            Conversation.id == conversation_id
        )
        if scope_partition_key is not None:
            statement = statement.where(Conversation.scope_partition_key == scope_partition_key)
        async with session_scope(self, session) as scoped:
            row = (await scoped.execute(statement)).one_or_none()
            return ConversationHistoryCursor(row.structural_version, row.append_seq) if row is not None else None

    async def get_conversation(
        self,
        conversation_id: str,
        user_id: str | None = None,
        *,
        scope_partition_key: str | None = None,
        scope_partition_keys: tuple[str, ...] | None = None,
        session: AsyncSession | None = None,
    ) -> ConversationData | None:
        """Get a conversation by ID."""
        try:
            async with session_scope(self, session) as scoped:
                db_conversation = await scoped.get(Conversation, conversation_id)
                if db_conversation is None:
                    return None
                conversation_scope_partition = typing_cast(Any, db_conversation).scope_partition_key
                if scope_partition_key is not None and conversation_scope_partition != scope_partition_key:
                    return None
                if scope_partition_keys is not None and conversation_scope_partition not in scope_partition_keys:
                    return None
                reads = ConversationReadStore(self)
                summary = (await reads.conversation_page_summaries(scoped, [conversation_id])).get(conversation_id)
                if summary is None:
                    return None
                latest_status, positive, negative, has_busy = summary
                read_states = await reads.conversation_read_states(scoped, [conversation_id], user_id=user_id)
                access_levels = await ConversationGrantStore(self).conversation_access_levels(
                    scoped, [conversation_id], user_id=user_id
                )
                return self._conversation_to_data(
                    db_conversation,
                    has_active_generation=has_busy,
                    latest_run_status=latest_status,
                    has_positive_feedback=positive,
                    has_negative_feedback=negative,
                    last_read_at=read_states.get(conversation_id),
                    access_level=access_levels.get(conversation_id),
                )

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get conversation {conversation_id}")
            raise

    async def find_conversation_by_origin(
        self,
        *,
        owner_user_id: str,
        origin_type: str,
        origin_id: str,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> ConversationData | None:
        """Return the conversation that matches ``(owner_user_id, origin_type, origin_id)``.

        Backed by the partial unique index ``ix_conversations_owner_origin_origin_id``
        (``origin_id IS NOT NULL``). Used by origin-based dedup callers
        (system, workflow, embedded, etc.) so the conversation id stays an
        opaque server-generated value instead of leaking the origin key.
        """
        try:
            async with session_scope(self, session) as scoped:
                stmt = (
                    select(Conversation)
                    .where(
                        Conversation.owner_user_id == owner_user_id,
                        Conversation.origin_type == origin_type,
                        Conversation.origin_id == origin_id,
                        (
                            Conversation.scope_partition_key.is_(None)
                            if scope_partition_key is None
                            else Conversation.scope_partition_key == scope_partition_key
                        ),
                    )
                    .limit(1)
                )
                db_conversation = (await scoped.execute(stmt)).scalar_one_or_none()
                if not db_conversation:
                    return None
                has_busy = await ConversationReadStore(self).conversation_has_active_agent_run(
                    scoped,
                    db_conversation.id,
                )
                return self._conversation_to_data(
                    db_conversation,
                    has_active_generation=has_busy,
                )
        except SQLAlchemyError as e:
            e.add_note(
                f"Failed to find conversation by origin owner_user_id={owner_user_id} origin_type={origin_type} "
                f"origin_id={origin_id}"
            )
            raise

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

    async def merge_conversation_metadata(
        self,
        conversation_id: str,
        metadata_delta: JsonObject,
        *,
        preserve_existing: bool = False,
        session: AsyncSession | None = None,
    ) -> None:
        """Merge metadata_delta into conversation metadata in one atomic JSONB ``||`` UPDATE, without a prior read."""
        try:
            async with write_scope(self, session) as scoped:
                await _fence_root_turn(scoped, conversation_id)
                current = "COALESCE(extra_metadata::jsonb, '{}'::jsonb)"
                delta = "CAST(:delta AS jsonb)"
                merged = f"{delta} || {current}" if preserve_existing else f"{current} || {delta}"
                stmt = text(
                    f"""
                    UPDATE conversations
                    SET extra_metadata = ({merged}),
                    updated_at = :updated_at
                    WHERE id = :conversation_id
                    """  # noqa: S608  # QRY-5[literal-fragment]: fixed jsonb merge expressions chosen by a bool
                )
                result = await scoped.execute(
                    stmt,
                    {
                        "delta": json.dumps(metadata_delta),
                        "updated_at": utc_now_aware(),
                        "conversation_id": conversation_id,
                    },
                )
            if (typing_cast(CursorResult[Any], result).rowcount or 0) > 0 and session is None:  # stubs: DML is Result
                await notify_conversation_stream_changed(conversation_id)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to merge conversation metadata for {conversation_id}")
            raise

    async def delete_conversation(self, conversation_id: str, *, session: AsyncSession | None = None) -> bool:
        """Delete a conversation and all related data."""
        try:
            async with write_scope(self, session) as scoped:
                db_conversation = await scoped.get(Conversation, conversation_id)
                if not db_conversation:
                    return False

                await scoped.delete(db_conversation)
            if session is None:
                await notify_conversation_stream_changed(conversation_id)
            return True
        except SQLAlchemyError as e:
            e.add_note(f"Failed to delete conversation {conversation_id}")
            raise

    async def replace_conversation_context_refs(
        self, conversation_id: str, refs: Sequence[ConversationContextRefData], *, session: AsyncSession | None = None
    ) -> list[ConversationContextRefData]:
        """Replace a conversation's context refs with the provided exact set."""
        now = utc_now_aware()
        desired_refs = dedupe_conversation_context_refs(refs)
        desired_by_key: dict[tuple[str, str, str, str], ConversationContextRefData] = {}
        for ref in desired_refs:
            relationship = ref.relationship
            desired_by_key[(ref.ref_system, ref.ref_type, ref.ref_id, relationship)] = ref.model_copy(
                update={"conversation_id": conversation_id, "relationship": relationship}
            )

        try:
            async with write_scope(self, session) as session:
                await _fence_root_turn(session, conversation_id)
                result = await session.execute(
                    select(ConversationContextRef).where(ConversationContextRef.conversation_id == conversation_id)
                )
                existing_by_key = {
                    (db_ref.ref_system, db_ref.ref_type, db_ref.ref_id, db_ref.relationship): db_ref
                    for db_ref in result.scalars().all()
                }

                persisted_refs: list[ConversationContextRef] = []
                for key, db_ref in existing_by_key.items():
                    if key not in desired_by_key:
                        await session.delete(db_ref)

                for key, ref in desired_by_key.items():
                    db_ref = existing_by_key.get(key)
                    if db_ref is None:
                        db_ref = ConversationContextRef(
                            id=ref.id
                            or self._context_ref_id(
                                conversation_id,
                                ref.ref_system,
                                ref.ref_type,
                                ref.ref_id,
                                ref.relationship,
                            ),
                            conversation_id=conversation_id,
                            ref_system=ref.ref_system,
                            ref_type=ref.ref_type,
                            ref_id=ref.ref_id,
                            relationship=ref.relationship,
                            label=ref.label,
                            extra_metadata=ref.metadata,
                            created_at=ref.created_at or now,
                            updated_at=ref.updated_at or now,
                        )
                        session.add(db_ref)
                    else:
                        db_ref.label = ref.label
                        db_ref.extra_metadata = ref.metadata
                        db_ref.updated_at = ref.updated_at or now
                    persisted_refs.append(db_ref)

                await session.flush()  # load server defaults before the scope commits
                return [self._conversation_context_ref_to_data(db_ref) for db_ref in persisted_refs]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to replace conversation context refs for {conversation_id}")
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

    # Conversation marker operations
    async def create_conversation_marker(
        self, marker: ConversationMarkerData, *, session: AsyncSession | None = None
    ) -> ConversationMarkerData:
        """Create a conversation marker."""
        try:
            async with write_scope(self, session) as scoped:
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
            return self._conversation_marker_to_data(db_marker)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to create conversation marker {marker.id}")
            raise

    async def get_conversation_marker(
        self, marker_id: str, *, session: AsyncSession | None = None
    ) -> ConversationMarkerData | None:
        """Get a conversation marker by ID."""
        try:
            async with session_scope(self, session) as scoped:
                db_marker = await scoped.get(ConversationMarker, marker_id)
                return self._conversation_marker_to_data(db_marker) if db_marker else None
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
            async with write_scope(self, session) as scoped:
                db_marker = await scoped.get(ConversationMarker, marker_id)
                if not db_marker:
                    return None

                if "value" in updates and not isinstance(updates["value"], dict):
                    raise ValueError("Conversation marker value must be a JSON object")
                self._apply_updates(db_marker, updates)
                db_marker.updated_at = utc_now_aware()
                if typing_cast(str, db_marker.state) == "resolved" and db_marker.resolved_at is None:
                    db_marker.resolved_at = db_marker.updated_at
                await scoped.flush()
            if session is None:
                await notify_conversation_stream_changed(db_marker.conversation_id)
            return self._conversation_marker_to_data(db_marker)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to update conversation marker {marker_id}")
            raise

    async def resolve_conversation_marker(
        self, marker_id: str, *, session: AsyncSession | None = None
    ) -> ConversationMarkerData | None:
        """Resolve a conversation marker."""
        now = utc_now_aware()
        async with write_scope(self, session) as scoped:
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
        return self._conversation_marker_to_data(marker)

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
        async with write_scope(self, session) as scoped:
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
        return [self._conversation_marker_to_data(marker) for marker in markers]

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
    async def _resolve_artifact_review_markers_in_session(
        session: AsyncSession,
        artifact_type: str,
    ) -> list[str]:
        now = utc_now_aware()
        result = await session.execute(
            text(
                """
                UPDATE conversation_markers AS markers
                   SET state = 'resolved',
                       resolved_at = :now,
                       updated_at = :now
                 WHERE markers.kind = 'needs_review'
                   AND markers.state = 'active'
                   AND markers.source_type = 'artifact'
                   AND markers.source_id IS NOT NULL
                   AND EXISTS (
                       SELECT 1
                         FROM artifact_instances AS artifacts
                        WHERE artifacts.id = markers.source_id
                          AND artifacts.artifact_type = :artifact_type
                   )
                RETURNING markers.conversation_id
                """
            ),
            {"artifact_type": artifact_type, "now": now},
        )
        return [row[0] for row in result.fetchall()]

    async def _reproject_artifact_review_markers_in_session(
        self,
        session: AsyncSession,
        artifact_type: str,
        projection: ArtifactReviewMarkerProjection,
    ) -> set[str]:
        projector = projection.projector
        if projector is None:
            raise ValueError("Review marker reprojection requires a projector")
        result = await session.execute(
            select(ArtifactInstance)
            .where(
                ArtifactInstance.artifact_type == artifact_type,
                ArtifactInstance.draft_owner_call_id.is_(None),
            )
            .order_by(ArtifactInstance.id)
            .with_for_update()
        )
        db_artifacts = result.scalars().all()
        resolved_by_event: set[str] = set()
        if projection.review_resolves_on:
            event_result = await session.execute(
                text(
                    """
                    SELECT DISTINCT instance.id
                    FROM artifact_instances AS instance
                    JOIN conversation_parts AS part
                      ON part.conversation_id = instance.conversation_id
                     AND part.extra_metadata->>'artifact_id' = instance.id
                    WHERE instance.artifact_type = :artifact_type
                      AND part.part_type = 'system_event'
                      AND part.replaced_at IS NULL
                      AND part.extra_metadata->>'trigger_type' = 'artifact_action'
                      AND CAST(:review_resolves_on AS jsonb)
                          ? (part.extra_metadata->>'artifact_action')
                      AND part.started_at >= instance.updated_at
                    """
                ),
                {
                    "artifact_type": artifact_type,
                    "review_resolves_on": json.dumps(sorted(projection.review_resolves_on)),
                },
            )
            resolved_by_event = {row[0] for row in event_result.fetchall()}

        event_resolver = min(projection.review_resolves_on, default=None)
        artifacts = []
        for db_artifact in db_artifacts:
            artifact = self._artifact_to_data(db_artifact)
            if artifact.id in resolved_by_event and event_resolver is not None:
                artifact = artifact.model_copy(update={"state": {**artifact.state, event_resolver: True}})
            artifacts.append(artifact)
        if not artifacts:
            return set()

        # Every review marker of the type's artifacts, locked in one statement (artifact locks are already held).
        marker_result = await session.execute(
            select(ConversationMarker)
            .where(
                ConversationMarker.kind == "needs_review",
                ConversationMarker.source_type == "artifact",
                ConversationMarker.source_id.in_(
                    select(ArtifactInstance.id).where(
                        ArtifactInstance.artifact_type == artifact_type,
                        ArtifactInstance.draft_owner_call_id.is_(None),
                    )
                ),
            )
            .order_by(ConversationMarker.id)
            .with_for_update()
        )
        markers = {
            (typing_cast(str, marker.conversation_id), typing_cast(str, marker.source_id)): marker
            for marker in marker_result.scalars().all()
        }
        changed_conversations: set[str] = set()
        inserts: list[dict[str, Any]] = []
        updates: list[dict[str, Any]] = []
        for artifact in artifacts:
            if artifact.draft is not None:
                continue
            db_marker = markers.get((artifact.conversation_id, artifact.id))
            existing = self._conversation_marker_to_data(db_marker) if db_marker is not None else None
            marker = projector(artifact, existing)
            if marker is None or marker == existing:
                continue
            self._validate_projected_review_marker(artifact, marker, db_marker)
            (inserts if db_marker is None else updates).append(marker.model_dump())
            changed_conversations.add(artifact.conversation_id)
        if inserts:
            await session.execute(insert(ConversationMarker), inserts)
        if updates:
            await session.execute(update(ConversationMarker), updates)
        return changed_conversations

    async def update_artifact_type_in_session(
        self,
        session: AsyncSession,
        artifact_id: str,
        artifact_type: str,
        review_marker_projection_factory: Callable[[JsonObject], ArtifactReviewMarkerProjection] | None,
        **artifact_updates: Any,
    ) -> tuple[JsonObject | None, set[str]]:
        """Update the catalog and review markers; caller commits before notifying returned conversations."""
        changed_conversations: set[str] = set()
        row = await self._update_db_artifact_in_session(
            session,
            artifact_id,
            **artifact_updates,
        )
        if row is None:
            return None, set()
        if review_marker_projection_factory is not None:
            projection = review_marker_projection_factory(row)
            if projection.artifact_type != artifact_type or projection.catalog_updated_at != row["updated_at"]:
                raise ValueError("Artifact review marker projection does not match the updated catalog row")
            if projection.projector is None:
                conversation_ids = await self._resolve_artifact_review_markers_in_session(
                    session,
                    artifact_type,
                )
                changed_conversations = set(conversation_ids)
            else:
                changed_conversations = await self._reproject_artifact_review_markers_in_session(
                    session,
                    artifact_type,
                    projection,
                )
        return row, changed_conversations

    async def update_db_artifact(
        self,
        artifact_id: str,
        artifact_type: str,
        review_marker_projection_factory: Callable[[JsonObject], ArtifactReviewMarkerProjection] | None,
        **artifact_updates: Any,
    ) -> JsonObject | None:
        """Update an artifact type and its affected markers atomically.

        Callers must explicitly pass the marker factory when review metadata
        changes. The factory receives the locked, updated catalog row.
        """
        changed_conversations: set[str] = set()
        try:
            async with write_scope(self, None) as owned:
                row, changed_conversations = await self.update_artifact_type_in_session(
                    owned, artifact_id, artifact_type, review_marker_projection_factory, **artifact_updates
                )
                if row is None:
                    return None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to update artifact {artifact_id!r} with review projection")
            raise

        await notify_conversation_streams_changed(changed_conversations)
        return row

    async def archive_artifact_type_in_session(
        self, session: AsyncSession, artifact_id: str, artifact_type: str
    ) -> tuple[bool, list[str]]:
        """Archive the catalog and resolve review markers; caller commits before notifying."""
        archived = await self._archive_db_artifact_in_session(session, artifact_id)
        conversation_ids = (
            await self._resolve_artifact_review_markers_in_session(session, artifact_type) if archived else []
        )
        return archived, conversation_ids

    async def archive_db_artifact(
        self,
        artifact_id: str,
        artifact_type: str,
    ) -> bool:
        """Archive a type and resolve its active review markers atomically."""
        try:
            async with write_scope(self, None) as owned:
                archived, conversation_ids = await self.archive_artifact_type_in_session(
                    owned, artifact_id, artifact_type
                )
        except SQLAlchemyError as e:
            e.add_note(f"Failed to archive artifact {artifact_id!r}")
            raise

        if archived:
            logger.info(
                f"Archived artifact {artifact_id!r}",
                event="artifact_archived",
                data={"artifact_id": artifact_id},
            )
        await notify_conversation_streams_changed(conversation_ids)
        return archived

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

    def _conversation_markers_query(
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
            async with session_scope(self, session) as scoped:
                stmt = self._conversation_markers_query(
                    conversation_id,
                    user_id=user_id,
                    kind=kind,
                    state=state,
                    limit=limit,
                    after=after,
                )
                result = await scoped.execute(with_legacy_offset(stmt, legacy_offset))
                return [self._conversation_marker_to_data(marker) for marker in result.scalars().all()]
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
            async with session_scope(self, session) as scoped:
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
                return [self._conversation_marker_to_data(marker) for marker in result.scalars().all()]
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
            async with session_scope(self, session) as scoped:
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

    # ArtifactInstance operations
    @staticmethod
    async def _lock_artifact_review_marker_projection(
        session: AsyncSession,
        projection: ArtifactPersistenceProjection,
        *,
        include_archived: bool = False,
    ) -> ArtifactReviewMarkerProjector | None:
        result = await session.execute(
            text(
                "SELECT updated_at FROM artifacts WHERE name = :artifact_type "
                "AND (archived_at IS NULL OR :include_archived) FOR SHARE"
            ),
            {"artifact_type": projection.artifact_type, "include_archived": include_archived},
        )
        catalog_updated_at = result.scalar_one_or_none()
        if catalog_updated_at != projection.catalog_updated_at:
            raise ArtifactCatalogChangedError(
                f"Artifact type {projection.artifact_type!r} changed during artifact persistence"
            )
        return projection.projector

    async def _lock_artifact_for_review_projection(
        self,
        session: AsyncSession,
        artifact_id: str,
        projection: ArtifactPersistenceProjection,
    ) -> tuple[ArtifactInstance | None, ArtifactReviewMarkerProjector | None]:
        # Archival gates creation only: existing instances keep their interaction state (including viewed) and
        # their updates keep the same locked catalog-version check.
        projector = await self._lock_artifact_review_marker_projection(session, projection, include_archived=True)
        result = await session.execute(
            select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
        )
        artifact = result.scalar_one_or_none()
        if artifact is not None and typing_cast(str, artifact.artifact_type) != projection.artifact_type:
            raise ValueError(
                f"Artifact {artifact_id!r} has type {artifact.artifact_type!r}, not {projection.artifact_type!r}"
            )
        return artifact, projector

    async def _project_artifact_review_marker(
        self,
        session: AsyncSession,
        artifact: ArtifactData,
        projector: ArtifactReviewMarkerProjector | None,
    ) -> bool:
        if artifact.draft is not None or projector is None:
            # A draft is invisible to the user until published; publication projects its marker.
            return False
        result = await session.execute(
            select(ConversationMarker)
            .where(
                ConversationMarker.conversation_id == artifact.conversation_id,
                ConversationMarker.kind == "needs_review",
                ConversationMarker.source_type == "artifact",
                ConversationMarker.source_id == artifact.id,
            )
            .with_for_update()
        )
        db_marker = result.scalar_one_or_none()
        existing = self._conversation_marker_to_data(db_marker) if db_marker is not None else None
        marker = projector(artifact, existing)
        if marker is None or marker == existing:
            return False
        self._validate_projected_review_marker(artifact, marker, db_marker)
        await session.merge(ConversationMarker(**marker.model_dump()))
        return True

    @staticmethod
    def _validate_projected_review_marker(
        artifact: ArtifactData, marker: ConversationMarkerData, db_marker: ConversationMarker | None
    ) -> None:
        if (
            marker.conversation_id != artifact.conversation_id
            or marker.kind != "needs_review"
            or marker.source_type != "artifact"
            or marker.source_id != artifact.id
        ):
            raise ValueError(f"Invalid review marker projection for artifact {artifact.id}")
        if db_marker is not None and typing_cast(str, db_marker.id) != marker.id:
            raise ValueError(f"Review marker id changed for artifact {artifact.id}")

    @staticmethod
    async def _project_terminal_approval_marker(
        session: AsyncSession,
        artifact: ArtifactData,
        projection: ArtifactPersistenceProjection,
    ) -> bool:
        if not isinstance(projection, ApprovalArtifactPersistenceProjection):
            return False
        status = artifact.state["status"]
        if type(status) is not str:
            raise TypeError(f"Approval artifact {artifact.id} status must be a string")
        status = ApprovalStatus(status)
        if status == ApprovalStatus.PENDING:
            return False
        reason = artifact.state["reason"]
        if reason is not None and type(reason) is not str:
            raise TypeError(f"Approval artifact {artifact.id} reason must be a string or null")

        result = await session.execute(
            select(ConversationMarker)
            .where(
                ConversationMarker.conversation_id == artifact.conversation_id,
                ConversationMarker.kind == "needs_approval",
                ConversationMarker.state == "active",
                ConversationMarker.source_type == "approval_request",
                ConversationMarker.source_id == artifact.id,
            )
            .with_for_update()
        )
        marker = typing_cast(Any, result.scalar_one_or_none())
        if marker is None:
            return False

        marker_value = marker.value
        if type(marker_value) is not dict:
            raise TypeError(f"Approval marker {marker.id} value must be an exact object")
        if "background" in marker_value:
            if marker_value["background"] is not True:
                raise ValueError(f"Approval marker {marker.id} has an invalid background contract")
            if "run_id" in marker_value:
                raise ValueError(f"Background approval marker {marker.id} must not include run_id")
            run_id = None
        else:
            if "run_id" not in marker_value:
                raise ValueError(f"Approval marker {marker.id} is missing its exact run_id contract")
            run_id = marker_value["run_id"]
            if run_id is not None and (type(run_id) is not str or not run_id or run_id != run_id.strip()):
                raise ValueError(f"Approval marker {marker.id} has an invalid run_id")

        now = func.timezone("UTC", func.clock_timestamp())
        marker.state = "resolved"
        marker.resolved_at = now
        marker.updated_at = now

        if run_id is not None and status == ApprovalStatus.ORPHANED:
            run_result = await session.execute(
                select(ConversationRun)
                .where(
                    ConversationRun.id == run_id,
                    ConversationRun.conversation_id == artifact.conversation_id,
                )
                .with_for_update()
            )
            run = typing_cast(Any, run_result.scalar_one_or_none())
            if run is not None and run.status == "waiting_for_user":
                run.status = "failed"
                run.completed_at = now
                run.updated_at = now
                run.error_info = {
                    "error_type": "APPROVAL_ORPHANED",
                    "approval_request_id": artifact.id,
                    "message": reason,
                }
        return True

    async def resolve_terminal_approval_markers(self, *, session: AsyncSession | None = None) -> int:
        """Repair attention left active by an already-resolved approval's lost stream."""
        terminal_approval = exists().where(
            ArtifactInstance.id == ConversationMarker.source_id,
            ArtifactInstance.conversation_id == ConversationMarker.conversation_id,
            ArtifactInstance.artifact_type == "approval_request",
            ArtifactInstance.state["status"]
            .as_string()
            .in_([status.value for status in ApprovalStatus if status != ApprovalStatus.PENDING]),
        )
        now = func.timezone("UTC", func.clock_timestamp())
        async with write_scope(self, session) as session:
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

    async def create_artifact(
        self,
        artifact: ArtifactData,
        *,
        review_marker_projection: ArtifactPersistenceProjection,
    ) -> ArtifactData:
        """Create an artifact and its review markers in one transaction."""
        return await self.create_artifact_with_system_events(
            artifact,
            (),
            review_marker_projection=review_marker_projection,
        )

    @staticmethod
    def _published_artifact_system_events(
        artifact: ArtifactData,
        system_events: Sequence[dict[str, Any]],
    ) -> Sequence[dict[str, Any]]:
        """Replay context describes only published artifacts; publication writes a draft's summary."""
        return () if artifact.draft is not None else system_events

    @staticmethod
    async def _fence_artifact_draft_writer(session: AsyncSession, conversation_id: str) -> None:
        """Hold the writer's authority (bound root-turn lease or background job claim) for this transaction."""
        from framework.batch.job_store import current_job_claim, lock_processing_claim_in_session
        from framework.services.conversation_root_turn_service import fence_current_root_turn
        from framework.services.response_write_fences import require_non_replay_writer

        require_non_replay_writer()
        claim = current_job_claim()
        if claim is not None:
            await lock_processing_claim_in_session(session, claim)
        await fence_current_root_turn(session, conversation_id)

    async def create_artifact_with_system_events(
        self,
        artifact: ArtifactData,
        system_events: Sequence[JsonObject],
        *,
        review_marker_projection: ArtifactPersistenceProjection,
        session: AsyncSession | None = None,
    ) -> ArtifactData:
        """Create an artifact and its deterministic replay context in one transaction."""
        if artifact.artifact_type != review_marker_projection.artifact_type:
            raise ValueError("Artifact type does not match its review marker projection")
        try:
            async with write_scope(self, session) as scoped:
                review_marker_projector = await self._lock_artifact_review_marker_projection(
                    scoped,
                    review_marker_projection,
                )
                draft = artifact.draft
                if draft is not None:
                    if system_events:
                        raise ValueError("A draft artifact has no replay context until it is published")
                    if draft.of_artifact_id is not None:
                        raise ValueError("Draft revisions are forked from their published artifact")
                    await self._fence_artifact_draft_writer(scoped, artifact.conversation_id)
                db_artifact = ArtifactInstance(
                    id=artifact.id,
                    conversation_id=artifact.conversation_id,
                    artifact_type=artifact.artifact_type,
                    content=artifact.content,
                    state=artifact.state,
                    created_by_part_id=artifact.created_by_part_id,
                    updated_by_part_id=artifact.updated_by_part_id,
                    draft_owner_call_id=draft.owner_call_id if draft is not None else None,
                    draft_publisher_call_id=draft.publisher_call_id if draft is not None else None,
                )
                scoped.add(db_artifact)
                await self._upsert_system_events_or_bump_conversation_activity(
                    scoped,
                    conversation_id=artifact.conversation_id,
                    system_events=system_events,
                )
                await scoped.flush()
                created = self._artifact_to_data(db_artifact)
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    created,
                    review_marker_projector,
                )
            if marker_changed and session is None:
                await notify_conversation_stream_changed(artifact.conversation_id)
            return created

        except SQLAlchemyError as e:
            e.add_note(f"Failed to create artifact and system events {artifact.id}")
            raise

    def _artifact_list_filters(
        self,
        *,
        user_id: str,
        artifact_type: str | None,
        state: str | None,
        exclude_artifact_types: Sequence[str],
        scope_partition_key: str | None = None,
    ) -> list[Any]:
        filters: list[Any] = [
            Conversation.live(),
            ArtifactInstance.conversation_id == Conversation.id,
            ArtifactInstance.draft_owner_call_id.is_(None),
            ConversationGrantStore.conversation_grant_exists(user_id=user_id, required_access_level="viewer"),
        ]
        if scope_partition_key is not None:
            filters.append(Conversation.scope_partition_key == scope_partition_key)
        if artifact_type is not None:
            filters.append(ArtifactInstance.artifact_type == artifact_type)
        if state is not None:
            filters.append(ArtifactInstance.state.op("->>")("status") == state)
        if exclude_artifact_types:
            filters.append(~ArtifactInstance.artifact_type.in_(tuple(exclude_artifact_types)))
        return filters

    async def list_artifacts_for_user(
        self,
        user_id: str,
        *,
        artifact_type: str | None = None,
        state: str | None = None,
        exclude_artifact_types: Sequence[str] = (),
        limit: int = 50,
        after: tuple[datetime, str] | None = None,
        scope_partition_key: str | None = None,
        legacy_offset: int = 0,
        session: AsyncSession | None = None,
    ) -> list[ArtifactData]:
        """Artifacts in conversations visible to a user, newest first, after the ``(created_at, id)`` position."""
        try:
            async with session_scope(self, session) as scoped:
                stmt = (
                    select(ArtifactInstance)
                    .join(Conversation, ArtifactInstance.conversation_id == Conversation.id)
                    .where(
                        *self._artifact_list_filters(
                            user_id=user_id,
                            artifact_type=artifact_type,
                            state=state,
                            exclude_artifact_types=exclude_artifact_types,
                            scope_partition_key=scope_partition_key,
                        )
                    )
                    .order_by(desc(ArtifactInstance.created_at), desc(ArtifactInstance.id))
                    .limit(limit)
                )
                if after is not None:
                    stmt = stmt.where(tuple_(ArtifactInstance.created_at, ArtifactInstance.id) < after)
                result = await scoped.execute(with_legacy_offset(stmt, legacy_offset))
                return [self._artifact_to_data(artifact) for artifact in result.scalars().all()]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list artifacts for user {user_id}")
            raise

    async def count_artifacts_for_user(
        self,
        user_id: str,
        *,
        artifact_type: str | None = None,
        state: str | None = None,
        exclude_artifact_types: Sequence[str] = (),
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> int:
        """Count artifacts matching ``list_artifacts_for_user`` filters."""
        try:
            async with session_scope(self, session) as scoped:
                stmt = (
                    select(func.count())
                    .select_from(ArtifactInstance)
                    .join(Conversation, ArtifactInstance.conversation_id == Conversation.id)
                    .where(
                        *self._artifact_list_filters(
                            user_id=user_id,
                            artifact_type=artifact_type,
                            state=state,
                            exclude_artifact_types=exclude_artifact_types,
                            scope_partition_key=scope_partition_key,
                        )
                    )
                )
                return int((await scoped.scalar(stmt)) or 0)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to count artifacts for user {user_id}")
            raise

    async def delete_artifact(self, artifact_id: str, *, session: AsyncSession | None = None) -> bool:
        """Delete an artifact and its review marker in one transaction."""
        try:
            async with write_scope(self, session) as scoped:
                result = await scoped.execute(
                    select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
                )
                artifact = result.scalar_one_or_none()
                if artifact is None:
                    return False
                conversation_id = typing_cast(str, artifact.conversation_id)
                await scoped.execute(
                    delete(ConversationMarker).where(
                        ConversationMarker.conversation_id == artifact.conversation_id,
                        ConversationMarker.kind == "needs_review",
                        ConversationMarker.source_type == "artifact",
                        ConversationMarker.source_id == artifact_id,
                    )
                )
                await scoped.delete(artifact)
            if session is None:
                await notify_conversation_stream_changed(conversation_id)
            return True
        except SQLAlchemyError as e:
            e.add_note(f"Failed to delete artifact {artifact_id}")
            raise

    async def update_artifact_state(
        self,
        artifact_id: str,
        state: JsonObject,
        *,
        review_marker_projection: ArtifactPersistenceProjection,
        session: AsyncSession | None = None,
    ) -> ArtifactData | None:
        """Update an artifact's state (user interaction state like sent, cancelled, etc.)."""
        try:
            artifact, _previous_state = await self._update_artifact_state_locked(
                artifact_id,
                state,
                review_marker_projection=review_marker_projection,
                session=session,
            )
            return artifact

        except SQLAlchemyError as e:
            e.add_note(f"Failed to update artifact state {artifact_id}")
            raise

    async def update_artifact_state_if_matches(
        self,
        artifact_id: str,
        state: JsonObject,
        expected_state: JsonObject,
        *,
        expected_content: JsonObject | None = None,
        required_approval_dispatch_job_id: str | None = None,
        review_marker_projection: ArtifactPersistenceProjection,
        session: AsyncSession | None = None,
    ) -> tuple[ArtifactData | None, JsonObject, bool]:
        """Update artifact state under lock only if expected current state values still match."""
        try:
            async with write_scope(self, session) as scoped:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    scoped,
                    artifact_id,
                    review_marker_projection,
                )
                if not db_artifact:
                    return None, {}, False

                current_content = db_artifact.content if isinstance(db_artifact.content, dict) else {}
                previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}
                if required_approval_dispatch_job_id is not None:
                    if not isinstance(review_marker_projection, ApprovalArtifactPersistenceProjection):
                        raise ValueError("A required approval dispatch belongs only to an approval projection")
                    active_dispatch = await scoped.scalar(
                        select(ApprovalDispatchWait.protocol)
                        .join(BatchJob, ApprovalDispatchWait.job_id == BatchJob.id)
                        .where(
                            BatchJob.id == required_approval_dispatch_job_id,
                            BatchJob.status.in_(("queued", "processing")),
                            ApprovalDispatchWait.approval_id == artifact_id,
                            BatchJob.created_by_user_id == current_content["user_id"],
                            BatchJob.job_metadata["config"]["conversation_id"].astext == db_artifact.conversation_id,
                            BatchJob.job_metadata["config"]["tool_call_id"].astext == current_content["call_id"],
                            BatchJob.job_metadata["config"]["approval_wait_id"].astext == artifact_id,
                        )
                        .with_for_update(read=True, of=BatchJob)
                    )
                    if active_dispatch is None:
                        return self._artifact_to_data(db_artifact), previous_state, False
                    if active_dispatch == "foreground_v1":
                        from framework.services.approval_dispatch_waits import foreground_dispatch_run_query

                        live_run = await scoped.scalar(
                            foreground_dispatch_run_query(required_approval_dispatch_job_id).with_for_update(
                                read=True, of=(ConversationRun, ForegroundApprovalCheckpoint)
                            )
                        )
                        if live_run is None:
                            return self._artifact_to_data(db_artifact), previous_state, False
                matches = (expected_content is None or json_values_equal(current_content, expected_content)) and all(
                    json_values_equal(previous_state.get(key), value) for key, value in expected_state.items()
                )
                if not matches:
                    return self._artifact_to_data(db_artifact), previous_state, False

                next_state = self._merge_artifact_state(
                    db_artifact.artifact_type,
                    previous_state,
                    state,
                )
                if json_values_equal(next_state, previous_state):
                    return self._artifact_to_data(db_artifact), previous_state, True

                db_artifact.state = next_state
                flag_modified(db_artifact, "state")
                db_artifact.updated_at = utc_now_aware()
                await self._bump_conversation_activity_for_artifact(scoped, db_artifact.conversation_id)
                updated_artifact = self._artifact_to_data(db_artifact)
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projector,
                )
                approval_marker_changed = await self._project_terminal_approval_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projection,
                )
            if session is None and (
                marker_changed
                or approval_marker_changed
                or isinstance(review_marker_projection, ApprovalArtifactPersistenceProjection)
            ):
                await notify_conversation_stream_changed(updated_artifact.conversation_id)
            return updated_artifact, previous_state, True

        except SQLAlchemyError as e:
            e.add_note(f"Failed to conditionally update artifact state {artifact_id}")
            raise

    async def _update_artifact_state_locked(
        self,
        artifact_id: str,
        state: dict[str, Any],
        *,
        review_marker_projection: ArtifactPersistenceProjection,
        session: AsyncSession | None = None,
    ) -> tuple[ArtifactData | None, dict[str, Any]]:
        async with write_scope(self, session) as scoped:
            db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                scoped,
                artifact_id,
                review_marker_projection,
            )
            if not db_artifact:
                return None, {}

            previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}

            # Lock and merge in one transaction so concurrent PATCHes serialize.
            next_state = self._merge_artifact_state(
                db_artifact.artifact_type,
                previous_state,
                state,
            )
            if json_values_equal(next_state, previous_state):
                return self._artifact_to_data(db_artifact), previous_state

            db_artifact.state = next_state
            flag_modified(db_artifact, "state")
            db_artifact.updated_at = utc_now_aware()  # ArtifactInstance.updated_at is TIMESTAMPTZ
            await self._bump_conversation_activity_for_artifact(scoped, db_artifact.conversation_id)
            updated_artifact = self._artifact_to_data(db_artifact)
            marker_changed = await self._project_artifact_review_marker(
                scoped,
                updated_artifact,
                review_marker_projector,
            )
        if marker_changed and session is None:
            await notify_conversation_stream_changed(updated_artifact.conversation_id)
        return updated_artifact, previous_state

    async def update_artifact_state_and_system_events(
        self,
        artifact_id: str,
        state: JsonObject,
        system_events: Sequence[JsonObject] = (),
        *,
        system_event_builder: Callable[
            [ArtifactData, JsonObject],
            Awaitable[Sequence[JsonObject]] | Sequence[JsonObject],
        ]
        | None = None,
        review_marker_projection: ArtifactReviewMarkerProjection,
        session: AsyncSession | None = None,
    ) -> tuple[ArtifactData | None, JsonObject]:
        """Update artifact state and upsert deterministic system-event parts atomically."""
        try:
            async with write_scope(self, session) as scoped:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    scoped,
                    artifact_id,
                    review_marker_projection,
                )
                if not db_artifact:
                    return None, {}

                previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}
                next_state = self._merge_artifact_state(
                    db_artifact.artifact_type,
                    previous_state,
                    state,
                )
                state_changed = not json_values_equal(next_state, previous_state)
                if state_changed:
                    db_artifact.state = next_state
                    flag_modified(db_artifact, "state")
                    db_artifact.updated_at = utc_now_aware()
                updated_artifact = self._artifact_to_data(db_artifact)
                resolved_system_events = await self._build_system_events(
                    system_event_builder,
                    updated_artifact,
                    previous_state,
                )
                resolved_system_events = self._published_artifact_system_events(
                    updated_artifact, [*resolved_system_events, *system_events]
                )
                conversation_changed = bool(state_changed or resolved_system_events)

                if state_changed:
                    await self._upsert_system_events_or_bump_conversation_activity(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                elif resolved_system_events:
                    await self._upsert_system_event_parts(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projector,
                )
            if (conversation_changed or marker_changed) and session is None:
                await notify_conversation_stream_changed(updated_artifact.conversation_id)
            return updated_artifact, previous_state

        except SQLAlchemyError as e:
            e.add_note(f"Failed to update artifact state and system events {artifact_id}")
            raise

    async def update_artifact_state_and_system_events_if_matches(
        self,
        artifact_id: str,
        state: JsonObject,
        expected_state: JsonObject,
        system_events: Sequence[JsonObject] = (),
        *,
        expected_content: JsonObject | None = None,
        system_event_builder: Callable[
            [ArtifactData, JsonObject],
            Awaitable[Sequence[JsonObject]] | Sequence[JsonObject],
        ]
        | None = None,
        review_marker_projection: ArtifactReviewMarkerProjection,
        session: AsyncSession | None = None,
    ) -> tuple[ArtifactData | None, JsonObject, bool]:
        """Update artifact state and upsert deterministic system-event parts atomically if state matches."""
        try:
            async with write_scope(self, session) as scoped:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    scoped,
                    artifact_id,
                    review_marker_projection,
                )
                if not db_artifact:
                    return None, {}, False

                current_content = db_artifact.content if isinstance(db_artifact.content, dict) else {}
                previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}
                matches = (expected_content is None or json_values_equal(current_content, expected_content)) and all(
                    json_values_equal(previous_state.get(key), value) for key, value in expected_state.items()
                )
                if not matches:
                    return self._artifact_to_data(db_artifact), previous_state, False

                next_state = self._merge_artifact_state(
                    db_artifact.artifact_type,
                    previous_state,
                    state,
                )
                state_changed = not json_values_equal(next_state, previous_state)
                if state_changed:
                    db_artifact.state = next_state
                    flag_modified(db_artifact, "state")
                    db_artifact.updated_at = utc_now_aware()
                updated_artifact = self._artifact_to_data(db_artifact)
                resolved_system_events = await self._build_system_events(
                    system_event_builder,
                    updated_artifact,
                    previous_state,
                )
                resolved_system_events = self._published_artifact_system_events(
                    updated_artifact, [*resolved_system_events, *system_events]
                )
                conversation_changed = bool(state_changed or resolved_system_events)

                if state_changed:
                    await self._upsert_system_events_or_bump_conversation_activity(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                elif resolved_system_events:
                    await self._upsert_system_event_parts(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projector,
                )
            if (conversation_changed or marker_changed) and session is None:
                await notify_conversation_stream_changed(updated_artifact.conversation_id)
            return updated_artifact, previous_state, True

        except SQLAlchemyError as e:
            e.add_note(f"Failed to conditionally update artifact state and system events {artifact_id}")
            raise

    @staticmethod
    def _merge_artifact_state(
        artifact_type: str,
        previous_state: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        return normalize_artifact_state(artifact_type, {**previous_state, **state})

    async def update_artifact_content(
        self,
        artifact_id: str,
        content: JsonObject,
        updated_by_part_id: str,
        expected_version: int | None = None,
        merge_content: bool = False,
        merge_content_base: JsonObject | None = None,
        bump_conversation_activity: bool = True,
        *,
        review_marker_projection: ArtifactPersistenceProjection,
        session: AsyncSession | None = None,
    ) -> ArtifactData | None:
        """Update an artifact's content (agent updating an existing artifact)."""
        try:
            async with write_scope(self, session) as scoped:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    scoped,
                    artifact_id,
                    review_marker_projection,
                )
                if not db_artifact:
                    return None

                self._raise_if_artifact_version_mismatch(db_artifact, artifact_id, expected_version)

                current_content = db_artifact.content if isinstance(db_artifact.content, dict) else {}
                if merge_content:
                    missing = object()
                    merged_content = dict(current_content)
                    for key, value in content.items():
                        if merge_content_base is None or current_content.get(key, missing) == merge_content_base.get(
                            key, missing
                        ):
                            merged_content[key] = value
                    content = merged_content
                if json_values_equal(content, current_content):
                    return self._artifact_to_data(db_artifact)

                db_artifact.content = content
                flag_modified(db_artifact, "content")
                db_artifact.updated_by_part_id = updated_by_part_id
                db_artifact.updated_at = utc_now_aware()  # ArtifactInstance.updated_at is TIMESTAMPTZ
                if bump_conversation_activity:
                    await self._bump_conversation_activity_for_artifact(scoped, db_artifact.conversation_id)
                updated_artifact = self._artifact_to_data(db_artifact)
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projector,
                )
            if marker_changed and session is None:
                await notify_conversation_stream_changed(updated_artifact.conversation_id)
            return updated_artifact

        except SQLAlchemyError as e:
            e.add_note(f"Failed to update artifact content {artifact_id}")
            raise

    async def update_artifact_content_with_system_events(
        self,
        artifact_id: str,
        content: JsonObject,
        updated_by_part_id: str,
        system_events: Sequence[JsonObject] = (),
        expected_version: int | None = None,
        preserve_content_keys: Sequence[str] = (),
        *,
        expected_updated_at: str | None = None,
        system_event_builder: Callable[
            [ArtifactData, JsonObject],
            Awaitable[Sequence[JsonObject]] | Sequence[JsonObject],
        ]
        | None = None,
        review_marker_projection: ArtifactReviewMarkerProjection,
        session: AsyncSession | None = None,
    ) -> ArtifactData | None:
        """Update artifact content and upsert deterministic system-event parts atomically."""
        try:
            async with write_scope(self, session) as scoped:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    scoped,
                    artifact_id,
                    review_marker_projection,
                )
                if not db_artifact:
                    return None

                self._raise_if_artifact_version_mismatch(db_artifact, artifact_id, expected_version)
                if expected_updated_at is not None and db_artifact.updated_at.isoformat() != expected_updated_at:
                    raise OptimisticLockError("This artifact changed. Refresh it before editing.")

                current_content = db_artifact.content if isinstance(db_artifact.content, dict) else {}
                if preserve_content_keys:
                    preserved_content = {
                        key: current_content[key] for key in preserve_content_keys if key in current_content
                    }
                    content = {**content, **preserved_content}
                content_changed = not json_values_equal(content, current_content)
                if content_changed:
                    db_artifact.content = content
                    flag_modified(db_artifact, "content")
                    db_artifact.updated_by_part_id = updated_by_part_id
                    db_artifact.updated_at = utc_now_aware()
                updated_artifact = self._artifact_to_data(db_artifact)
                resolved_system_events = await self._build_system_events(
                    system_event_builder,
                    updated_artifact,
                    current_content,
                )
                resolved_system_events = self._published_artifact_system_events(
                    updated_artifact, [*resolved_system_events, *system_events]
                )

                if content_changed:
                    await self._upsert_system_events_or_bump_conversation_activity(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                elif resolved_system_events:
                    await self._upsert_system_event_parts(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projector,
                )
            if marker_changed and session is None:
                await notify_conversation_stream_changed(updated_artifact.conversation_id)
            return updated_artifact

        except SQLAlchemyError as e:
            e.add_note(f"Failed to update artifact content and system events {artifact_id}")
            raise

    @staticmethod
    def _verify_selected_artifact_draft(current: ArtifactData | None, selected: ArtifactData) -> None:
        """Publication uses exactly the private draft selected before acquiring database locks."""
        if (
            current is None
            or selected.draft is None
            or current.id != selected.id
            or current.artifact_type != selected.artifact_type
            or current.conversation_id != selected.conversation_id
            or current.draft != selected.draft
            or not json_values_equal(current.content, selected.content)
            or not json_values_equal(current.state, selected.state)
        ):
            raise ArtifactContentConflict("The selected draft changed before it could be presented")

    async def update_artifact_content_state_with_system_events(
        self,
        artifact_id: str,
        content: JsonObject,
        state: JsonObject,
        updated_by_part_id: str,
        system_events: Sequence[JsonObject] = (),
        *,
        expected_content_hash: str | None = None,
        content_transformer: Callable[[ArtifactData], JsonObject] | None = None,
        system_event_builder: Callable[
            [ArtifactData],
            Awaitable[Sequence[JsonObject]] | Sequence[JsonObject],
        ]
        | None = None,
        review_marker_projection: ArtifactPersistenceProjection,
        published_draft_revision_id: str | None = None,
        selected_draft: ArtifactData | None = None,
        session: AsyncSession | None = None,
    ) -> ArtifactData | None:
        """Update artifact content/state and upsert deterministic system-event parts atomically.

        ``published_draft_revision_id`` names the child draft revision whose content this update publishes; the
        draft is rebased onto the result in the same transaction, guarded by ``expected_content_hash``.
        """
        if (published_draft_revision_id is None) != (selected_draft is None):
            raise ValueError("Draft publication requires exactly its selected draft snapshot")
        if selected_draft is not None and (
            selected_draft.id != published_draft_revision_id
            or selected_draft.draft is None
            or selected_draft.draft.of_artifact_id != artifact_id
            or selected_draft.draft.base_content_hash != expected_content_hash
            or not json_values_equal(content, selected_draft.content)
            or not json_values_equal(state, selected_draft.state)
        ):
            raise ValueError("Draft publication does not match its selected draft snapshot")
        if published_draft_revision_id is not None and expected_content_hash is None:
            raise ValueError("Publishing a draft revision requires the hash it was based on")
        try:
            async with write_scope(self, session) as scoped:
                if selected_draft is not None:
                    await self._fence_artifact_draft_writer(scoped, selected_draft.conversation_id)
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    scoped,
                    artifact_id,
                    review_marker_projection,
                )
                if not db_artifact:
                    if selected_draft is not None:
                        raise ArtifactContentConflict("The published artifact no longer exists")
                    return None
                if selected_draft is not None:
                    if db_artifact.draft_owner_call_id is not None:
                        raise ValueError(f"Artifact {artifact_id!r} is a draft, not a published artifact")
                    revision = await scoped.scalar(
                        select(ArtifactInstance)
                        .where(ArtifactInstance.id == published_draft_revision_id)
                        .with_for_update()
                    )
                    self._verify_selected_artifact_draft(
                        self._artifact_to_data(revision) if revision is not None else None, selected_draft
                    )
                    if (
                        typing_cast(str, db_artifact.conversation_id) != selected_draft.conversation_id
                        or typing_cast(str, db_artifact.artifact_type) != selected_draft.artifact_type
                    ):
                        raise ArtifactContentConflict("The published artifact no longer matches the selected draft")

                previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}
                current_content = db_artifact.content if isinstance(db_artifact.content, dict) else {}
                if expected_content_hash is not None and canonical_json_hash(current_content) != expected_content_hash:
                    raise ArtifactContentConflict("Artifact content changed. Read the current content before retrying.")
                if content_transformer is not None:
                    content = content_transformer(self._artifact_to_data(db_artifact))
                next_state = self._merge_artifact_state(db_artifact.artifact_type, previous_state, state)
                content_changed = not json_values_equal(content, current_content)
                state_changed = not json_values_equal(next_state, previous_state)
                if content_changed:
                    db_artifact.content = content
                    flag_modified(db_artifact, "content")
                    db_artifact.updated_by_part_id = updated_by_part_id
                if state_changed:
                    db_artifact.state = next_state
                    flag_modified(db_artifact, "state")
                if content_changed or state_changed:
                    db_artifact.updated_at = utc_now_aware()
                updated_artifact = self._artifact_to_data(db_artifact)
                resolved_system_events = await self._build_system_events(system_event_builder, updated_artifact)
                resolved_system_events = self._published_artifact_system_events(
                    updated_artifact, [*resolved_system_events, *system_events]
                )
                conversation_changed = bool(content_changed or state_changed or resolved_system_events)

                if content_changed or state_changed:
                    await self._upsert_system_events_or_bump_conversation_activity(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                elif resolved_system_events:
                    await self._upsert_system_event_parts(
                        scoped,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                marker_changed = await self._project_artifact_review_marker(
                    scoped,
                    updated_artifact,
                    review_marker_projector,
                )
                if published_draft_revision_id is not None:
                    rebased = await scoped.execute(
                        text(
                            "UPDATE artifact_instances SET draft_base_content_hash = :published_hash "
                            "WHERE id = :draft_id AND draft_of_artifact_id = :artifact_id "
                            "AND draft_base_content_hash = :base_hash"
                        ),
                        {
                            "published_hash": canonical_json_hash(updated_artifact.content),
                            "draft_id": published_draft_revision_id,
                            "artifact_id": artifact_id,
                            "base_hash": expected_content_hash,
                        },
                    )
                    if typing_cast(CursorResult[Any], rebased).rowcount != 1:  # stubs type DML execute() as Result
                        raise ArtifactContentConflict(
                            f"Draft revision {published_draft_revision_id!r} was published concurrently"
                        )
            if (conversation_changed or marker_changed) and session is None:
                await notify_conversation_stream_changed(updated_artifact.conversation_id)
            return updated_artifact

        except SQLAlchemyError as e:
            e.add_note(f"Failed to update artifact content/state and system events {artifact_id}")
            raise

    async def fork_artifact_draft_revision(
        self,
        artifact_id: str,
        *,
        draft_id: str,
        conversation_id: str,
        owner_call_id: str,
        publisher_call_id: str | None,
        session: AsyncSession | None = None,
    ) -> ArtifactData:
        """Return the execution's draft revision of a published artifact, copying it on first write."""
        async with write_scope(self, session) as session:
            await self._fence_artifact_draft_writer(session, conversation_id)
            published = await session.scalar(
                select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
            )
            if published is None:
                raise ValueError(f"Artifact {artifact_id!r} does not exist")
            if published.draft_owner_call_id is not None:
                raise ValueError(f"Artifact {artifact_id!r} is a draft, not a published artifact")
            if typing_cast(str, published.conversation_id) != conversation_id:
                raise ArtifactContentConflict("Artifact moved out of the authoring conversation")
            await session.execute(
                pg_insert(ArtifactInstance)
                .values(
                    id=draft_id,
                    conversation_id=conversation_id,
                    artifact_type=published.artifact_type,
                    content=published.content,
                    state=published.state,
                    created_by_part_id=published.created_by_part_id,
                    updated_by_part_id=published.updated_by_part_id,
                    draft_owner_call_id=owner_call_id,
                    draft_publisher_call_id=publisher_call_id,
                    draft_of_artifact_id=artifact_id,
                    draft_base_content_hash=canonical_json_hash(published.content),
                )
                .on_conflict_do_nothing(
                    index_elements=["draft_of_artifact_id", "draft_owner_call_id"],
                    index_where=text("draft_of_artifact_id IS NOT NULL"),
                )
            )
            revision = await session.scalar(
                select(ArtifactInstance).where(
                    ArtifactInstance.draft_of_artifact_id == artifact_id,
                    ArtifactInstance.draft_owner_call_id == owner_call_id,
                )
            )
            return self._artifact_to_data(typing_cast(ArtifactInstance, revision))

    async def publish_artifact_draft(
        self,
        artifact_id: str,
        *,
        owner_call_id: str,
        selected_draft: ArtifactData,
        system_event_builder: Callable[[ArtifactData], Awaitable[Sequence[JsonObject]]],
        review_marker_projection: ArtifactPersistenceProjection,
        session: AsyncSession | None = None,
    ) -> ArtifactData:
        """Make a root-presentable new-artifact draft visible, writing the replay context it withheld."""
        async with write_scope(self, session) as scoped:
            if selected_draft.id != artifact_id:
                raise ValueError("Selected draft id does not match the publication target")
            await self._fence_artifact_draft_writer(scoped, selected_draft.conversation_id)
            db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                scoped, artifact_id, review_marker_projection
            )
            if db_artifact is None:
                raise ArtifactContentConflict(f"Selected draft {artifact_id!r} no longer exists")
            self._verify_selected_artifact_draft(self._artifact_to_data(db_artifact), selected_draft)
            draft = self._artifact_to_data(db_artifact).draft
            if (
                draft is None
                or draft.owner_call_id != owner_call_id
                or draft.publisher_call_id is not None
                or draft.of_artifact_id is not None
            ):
                raise ArtifactContentConflict(f"Draft {artifact_id!r} changed hands before it could be published")
            conversation_id = typing_cast(str, db_artifact.conversation_id)
            db_artifact.draft_owner_call_id = None
            db_artifact.draft_publisher_call_id = None
            published = self._artifact_to_data(db_artifact)
            await self._upsert_system_events_or_bump_conversation_activity(
                scoped,
                conversation_id=conversation_id,
                system_events=await system_event_builder(published),
            )
            await self._project_artifact_review_marker(scoped, published, review_marker_projector)
        if session is None:
            await notify_conversation_stream_changed(conversation_id)
        return published

    async def promote_artifact_draft(
        self,
        artifact_id: str,
        *,
        owner_call_id: str,
        selected_draft: ArtifactData,
        presenter_call_id: str,
        publisher_call_id: str | None,
        session: AsyncSession | None = None,
    ) -> ArtifactData:
        """Hand a child's draft to the nested manager that presented it; that manager's parent publishes next."""
        try:
            async with write_scope(self, session) as session:
                if selected_draft.id != artifact_id:
                    raise ValueError("Selected draft id does not match the publication target")
                await self._fence_artifact_draft_writer(session, selected_draft.conversation_id)
                db_artifact = await session.scalar(
                    select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
                )
                self._verify_selected_artifact_draft(
                    self._artifact_to_data(db_artifact) if db_artifact is not None else None, selected_draft
                )
                if (
                    db_artifact is None
                    or (draft := self._artifact_to_data(db_artifact).draft) is None
                    or draft.owner_call_id != owner_call_id
                    or draft.publisher_call_id != presenter_call_id
                ):
                    raise ArtifactContentConflict(f"Draft {artifact_id!r} changed hands before it could be presented")
                db_artifact.draft_owner_call_id = presenter_call_id
                db_artifact.draft_publisher_call_id = publisher_call_id
                await session.flush()
                return self._artifact_to_data(db_artifact)
        except IntegrityError as exc:
            raise ArtifactContentConflict(
                f"Draft {artifact_id!r} revises an artifact this agent already holds its own draft of"
            ) from exc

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

    async def upsert_artifact_action_and_project_review_marker(
        self,
        *,
        conversation_id: str,
        system_event: JsonObject,
        artifact_id: str,
        action_name: str,
        event_limit: int,
        review_marker_projection: ArtifactReviewMarkerProjection,
        expected_updated_at: str | None = None,
        outbox_intent: tuple[str, JsonObject] | None = None,
        session: AsyncSession | None = None,
    ) -> bool:
        """Persist an artifact action against the catalog policy loaded by its caller."""
        from framework.services.outbox_service import enqueue_outbox_in_session, schedule_outbox_apply

        outbox_id: str | None = None
        async with write_scope(self, session) as scoped:
            db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                scoped,
                artifact_id,
                review_marker_projection,
            )
            if db_artifact is None:
                raise ValueError(f"Artifact {artifact_id!r} does not exist")
            if typing_cast(str, db_artifact.conversation_id) != conversation_id:
                raise ValueError(f"Artifact {artifact_id!r} does not belong to conversation {conversation_id!r}")
            if db_artifact.draft_owner_call_id is not None:
                raise ValueError(f"Artifact {artifact_id!r} is an unpublished draft and accepts no actions")
            part_id = system_event.get("part_id")
            if not isinstance(part_id, str) or not part_id:
                raise ValueError("Artifact action system event requires a non-empty part_id")
            prefix = f"ctx_action_{artifact_id}_{action_name}_"
            count_result = await scoped.execute(
                text(
                    """
                    SELECT
                        EXISTS (
                            SELECT 1
                            FROM conversation_parts
                            WHERE conversation_id = :conversation_id
                              AND id = :part_id
                        ) AS existing_event,
                        count(*) FILTER (WHERE strpos(id, :prefix) = 1) AS event_count
                    FROM conversation_parts
                    WHERE conversation_id = :conversation_id
                      AND part_type = 'system_event'
                      AND replaced_at IS NULL
                    """
                ),
                {
                    "conversation_id": conversation_id,
                    "part_id": part_id,
                    "prefix": prefix,
                },
            )
            count = count_result.one()
            if count.existing_event:
                return False
            if expected_updated_at is not None and db_artifact.updated_at.isoformat() != expected_updated_at:
                raise ArtifactContentConflict("This artifact changed. Reload it before submitting.")
            if int(count.event_count or 0) >= event_limit:
                raise ArtifactActionEventLimitError(
                    f"Artifact action {action_name!r} already has {event_limit} recorded events "
                    f"for artifact {artifact_id}."
                )
            await self._upsert_system_event_parts(
                scoped,
                conversation_id=conversation_id,
                system_events=(system_event,),
            )
            if outbox_intent is not None:
                outbox_id = await enqueue_outbox_in_session(scoped, outbox_intent[0], outbox_intent[1])
            if action_name in review_marker_projection.review_resolves_on:
                artifact = self._artifact_to_data(db_artifact)
                artifact = artifact.model_copy(update={"state": {**artifact.state, action_name: True}})
                await self._project_artifact_review_marker(
                    scoped,
                    artifact,
                    review_marker_projector,
                )
        if session is not None:  # the caller's commit owns the outbox wake and the stream wake
            return True
        if outbox_id is not None and outbox_intent is not None:
            try:
                schedule_outbox_apply(outbox_id, outbox_intent[0], outbox_intent[1])
            except RuntimeError:
                logger.warning(
                    "Artifact action committed; the outbox worker will apply its follow-up",
                    event="artifact.action.inline_wake_failed",
                    data={"artifact_id": artifact_id, "outbox_id": outbox_id},
                    exc_info=True,
                )
        await notify_conversation_stream_changed(conversation_id)
        return True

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
