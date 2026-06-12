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

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from inspect import isawaitable
import json
from types import SimpleNamespace
from typing import Any, cast as typing_cast
import uuid

from sqlalchemy import Integer, and_, case, cast, desc, exists, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from framework.artifacts.specs import normalize_artifact_state
from framework.database.agent_mapping import agent_model_to_config
from framework.database.base import (
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_ATTENTION_PRIORITIES,
    CONVERSATION_ATTENTION_STATUSES,
    CONVERSATION_GRANT_ACCESS_ORDER,
    CONVERSATION_OWNER_GRANT_SOURCE,
    CONVERSATION_PART_STATUSES,
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    CONVERSATION_RUN_TERMINAL_STATUSES,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR,
    CONVERSATION_TENANT_GRANTEE_ID,
    EXECUTION_REQUEST_PART_TYPES,
    SYSTEM_EVENT_PART_TYPE,
    ArtifactData,
    AttachmentData,
    AttachmentLinkingError,
    ConversationContextRefData,
    ConversationData,
    ConversationGrantData,
    ConversationMarkerData,
    ConversationPartData,
    ConversationRecallMatch,
    ConversationRunData,
    DatabaseConfig,
    DatabaseInterface,
    ExecutionMetricData,
    MemoryData,
    MemoryMutationData,
    PromptBlockData,
    PromptConfigData,
    UserSettingsData,
    WikiDirectorySummaryData,
    WikiPageData,
    WikiPageSummaryData,
    WikiTreeEntryData,
    asyncpg_pgbouncer_connect_args,
    dedupe_conversation_context_refs,
    is_execution_request_part_type,
    is_user_visible_part,
    response_part_type_for_request,
    split_conversation_origin_type_filter,
    validate_conversation_grant_source,
    validate_conversation_grant_values,
    with_pgbouncer_dialect_args,
)
from framework.database.migration_models import (
    Agent,
    ArtifactInstance,
    Attachment,
    Conversation,
    ConversationContextRef,
    ConversationGrant,
    ConversationMarker,
    ConversationPart,
    ConversationRun,
    ConversationUserState,
    ExecutionMetric,
    Memory,
    PromptBlock,
    PromptConfig,
    UserSettings,
    WikiPage,
    active_parts_filter,
    visible_root_message_part_filter,
    visible_root_message_sql,
)
from framework.logging.enhanced_logger import get_logger
from framework.memory.recall import ARCHIVAL_RECALL_SQL, FTS_QUERY_TSQUERY_SQL, ArchivalMemoryMatch
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from framework.services.conversation_stream_signatures import pending_execution_signature
from framework.services.execution_contract import PENDING_EXECUTION_STATUSES, is_terminal_status
from framework.utils.datetime_utils import utc_now_aware, utc_now_naive

logger = get_logger()
_SETTINGS_MISSING: object = object()


def _deep_merge_settings(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, base_value in base.items():
        override_value = override.get(key, _SETTINGS_MISSING)
        if isinstance(base_value, dict):
            nested_override = override_value if isinstance(override_value, dict) else {}
            result[key] = _deep_merge_settings(base_value, nested_override)
        elif override_value is _SETTINGS_MISSING:
            result[key] = list(base_value) if isinstance(base_value, list) else base_value
        else:
            result[key] = list(override_value) if isinstance(override_value, list) else override_value
    for key, override_value in override.items():
        if key in result:
            continue
        if isinstance(override_value, dict):
            result[key] = _deep_merge_settings(override_value, {})
        elif isinstance(override_value, list):
            result[key] = list(override_value)
        else:
            result[key] = override_value
    return result


def _attachment_link_conflicts(
    attachment: Attachment,
    *,
    part_id: str,
    conversation_id: str | None,
) -> bool:
    attachment_conversation_id = typing_cast(str | None, attachment.conversation_id)
    attachment_part_id = typing_cast(str | None, attachment.part_id)

    if (
        conversation_id is not None
        and attachment_conversation_id is not None
        and attachment_conversation_id != conversation_id
    ):
        return True
    return attachment_part_id is not None and attachment_part_id != part_id


def _validate_optional_scope_filter(value: str | None, field_name: str) -> str | None:
    """Validate optional scoped conversation-search filters."""
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} must be a non-empty string when provided")
    if value != value.strip():
        raise ValueError(f"{field_name} cannot include leading or trailing whitespace")
    return value


def _validate_agent_name(value: Any) -> str:
    """Validate agent names at the persistence boundary without silently repairing them."""
    if not isinstance(value, str) or not value:
        raise ValueError("Agent name is required")
    if value != value.strip():
        raise ValueError("Agent name cannot include leading or trailing whitespace")
    return value


def _escape_like_pattern(value: str) -> str:
    """Escape user input for a literal ILIKE substring match."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _validate_positive_query_limit(method_name: str, limit: int) -> int:
    if type(limit) is not int:
        raise ValueError(f"{method_name}: limit must be an integer")
    if limit <= 0:
        raise ValueError(f"{method_name}: limit must be positive, got {limit}")
    return limit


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
            self.engine = create_async_engine(
                with_pgbouncer_dialect_args(self.config.connection_string, self.config.pgbouncer_mode),
                pool_size=self.config.pool_size,
                max_overflow=self.config.max_overflow,
                pool_timeout=self.config.pool_timeout,
                pool_recycle=self.config.pool_recycle,
                echo=self.config.echo,
                connect_args=asyncpg_pgbouncer_connect_args(self.config.pgbouncer_mode),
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
        except (ConnectionError, RuntimeError, OSError, SQLAlchemyError) as e:
            logger.warning(f"Database health check failed: {e}")
            return False

    # SQLAlchemy reserves ``metadata`` for the MetaData registry, so ORM
    # models use ``extra_metadata`` as the column. Service layer uses
    # the friendlier ``metadata`` — this map translates for generic helpers.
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
    def _active_attention_marker_exists(
        *,
        kind: str | None = None,
        user_id: str | None = None,
    ) -> Any:
        clauses: list[Any] = [
            ConversationMarker.conversation_id == Conversation.id,
            ConversationMarker.state == "active",
            (
                ConversationMarker.kind.in_(CONVERSATION_ATTENTION_PRIORITIES)
                if kind is None
                else ConversationMarker.kind == kind
            ),
        ]
        if user_id is None:
            clauses.append(ConversationMarker.user_id.is_(None))
        else:
            clauses.append(or_(ConversationMarker.user_id == user_id, ConversationMarker.user_id.is_(None)))
        return exists(select(ConversationMarker.id).where(and_(*clauses)))

    def _attention_status_filter_clause(
        self,
        *,
        attention_status: str,
        user_id: str | None,
    ) -> Any:
        if attention_status not in CONVERSATION_ATTENTION_STATUSES:
            raise ValueError(f"Unsupported conversation attention status: {attention_status}")

        has_approval = self._active_attention_marker_exists(kind="needs_approval", user_id=user_id)
        has_reply = self._active_attention_marker_exists(kind="needs_reply", user_id=user_id)
        has_review = self._active_attention_marker_exists(kind="needs_review", user_id=user_id)

        if attention_status == "needs_approval":
            return has_approval
        if attention_status == "needs_reply":
            return and_(has_reply, ~has_approval)
        if attention_status == "needs_review":
            return and_(has_review, ~has_approval, ~has_reply)
        return ~self._active_attention_marker_exists(user_id=user_id)

    def _conversation_list_filters(
        self,
        *,
        user_id: str | None = None,
        agent_id: str | None = None,
        origin_type: str | None = None,
        context_ref_filter: dict[str, str] | None = None,
        exclude_origin_type: str | None = None,
        attention_status: str | None = None,
        attention_user_id: str | None = None,
    ) -> list[Any]:
        """Shared filters for list/count conversation queries."""
        filters: list[Any] = [Conversation.is_active]
        included_origin_types = split_conversation_origin_type_filter(origin_type)
        excluded_origin_types = [part.strip() for part in (exclude_origin_type or "").split(",") if part.strip()]

        if user_id:
            filters.append(self._conversation_grant_exists(user_id=user_id, required_access_level="viewer"))

        if agent_id:
            filters.append(Conversation.agent_id == agent_id)

        if len(included_origin_types) == 1:
            filters.append(Conversation.origin_type == included_origin_types[0])
        elif included_origin_types:
            filters.append(Conversation.origin_type.in_(included_origin_types))

        if context_ref_filter:
            ref_conditions = [
                ConversationContextRef.conversation_id == Conversation.id,
                ConversationContextRef.ref_system == context_ref_filter["ref_system"],
                ConversationContextRef.ref_type == context_ref_filter["ref_type"],
                ConversationContextRef.ref_id == context_ref_filter["ref_id"],
            ]
            if context_ref_filter.get("relationship"):
                ref_conditions.append(ConversationContextRef.relationship == context_ref_filter["relationship"])
            filters.append(exists().where(*ref_conditions))

        if len(excluded_origin_types) == 1:
            filters.append(
                or_(
                    Conversation.origin_type.is_(None),
                    Conversation.origin_type != excluded_origin_types[0],
                )
            )
        elif excluded_origin_types:
            filters.append(
                or_(
                    Conversation.origin_type.is_(None),
                    ~Conversation.origin_type.in_(excluded_origin_types),
                )
            )

        if attention_status:
            filters.append(
                self._attention_status_filter_clause(
                    attention_status=attention_status,
                    user_id=attention_user_id,
                )
            )

        return filters

    @staticmethod
    def _levels_satisfying(required_access_level: str) -> list[str]:
        if required_access_level not in CONVERSATION_GRANT_ACCESS_ORDER:
            raise ValueError(f"Unsupported conversation access level: {required_access_level}")
        required_rank = CONVERSATION_GRANT_ACCESS_ORDER[required_access_level]
        return [level for level, rank in CONVERSATION_GRANT_ACCESS_ORDER.items() if rank >= required_rank]

    def _conversation_grant_exists(self, *, user_id: str, required_access_level: str) -> Any:
        allowed_levels = self._levels_satisfying(required_access_level)
        return exists().where(
            ConversationGrant.conversation_id == Conversation.id,
            ConversationGrant.revoked_at.is_(None),
            ConversationGrant.access_level.in_(allowed_levels),
            or_(
                and_(ConversationGrant.grantee_type == "user", ConversationGrant.grantee_id == user_id),
                and_(
                    ConversationGrant.grantee_type == "tenant",
                    ConversationGrant.grantee_id == CONVERSATION_TENANT_GRANTEE_ID,
                ),
            ),
        )

    @staticmethod
    def _grant_id(conversation_id: str, grantee_type: str, grantee_id: str) -> str:
        key = f"{conversation_id}:{grantee_type}:{grantee_id}"
        return f"cg_{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:24]}"

    @staticmethod
    def _user_state_id(conversation_id: str, user_id: str) -> str:
        return f"cus_{uuid.uuid5(uuid.NAMESPACE_URL, f'{conversation_id}:{user_id}').hex[:24]}"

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
    async def create_conversation(self, conversation: ConversationData) -> ConversationData:
        """Create a new conversation."""
        try:
            async with self.async_session_factory() as session:
                db_conversation = Conversation(
                    id=conversation.id,
                    owner_user_id=conversation.owner_user_id,
                    title=conversation.title,
                    agent_id=conversation.agent_id,
                    extra_metadata=conversation.metadata,
                    origin_type=conversation.origin_type,
                    origin_id=conversation.origin_id,
                    origin_metadata=conversation.origin_metadata,
                    created_at=conversation.created_at,
                    updated_at=conversation.updated_at,
                    is_active=conversation.is_active,
                    replay_version=conversation.replay_version,
                )
                session.add(db_conversation)
                now = conversation.created_at
                grants = list(conversation.access_grants or [])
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
                            id=grant.id or self._grant_id(conversation.id, grantee_type, grantee_id),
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
                await session.commit()
                return self._conversation_to_data(db_conversation)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create conversation {conversation.id}: {e}")
            raise

    async def get_conversation(self, conversation_id: str, user_id: str | None = None) -> ConversationData | None:
        """Get a conversation by ID."""
        try:
            async with self.async_session_factory() as session:
                db_conversation = await session.get(Conversation, conversation_id)
                if not db_conversation:
                    return None
                has_busy = await self._conversation_has_active_agent_run(
                    session,
                    conversation_id,
                )
                return self._conversation_to_data(
                    db_conversation,
                    has_active_generation=has_busy,
                    last_read_at=(
                        await self._conversation_read_states(session, [conversation_id], user_id=user_id)
                    ).get(conversation_id),
                    access_level=(
                        await self._conversation_access_levels(session, [conversation_id], user_id=user_id)
                    ).get(conversation_id),
                )

        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation {conversation_id}: {e}")
            raise

    async def find_conversation_by_origin(
        self,
        *,
        owner_user_id: str,
        origin_type: str,
        origin_id: str,
    ) -> ConversationData | None:
        """Return the conversation that matches ``(owner_user_id, origin_type, origin_id)``.

        Backed by the partial unique index ``ix_conversations_owner_origin_origin_id``
        (``origin_id IS NOT NULL``). Used by origin-based dedup callers
        (system, workflow, embedded, etc.) so the conversation id stays an
        opaque server-generated value instead of leaking the origin key.
        """
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(Conversation)
                    .where(
                        Conversation.owner_user_id == owner_user_id,
                        Conversation.origin_type == origin_type,
                        Conversation.origin_id == origin_id,
                    )
                    .limit(1)
                )
                db_conversation = (await session.execute(stmt)).scalar_one_or_none()
                if not db_conversation:
                    return None
                has_busy = await self._conversation_has_active_agent_run(
                    session,
                    db_conversation.id,
                )
                return self._conversation_to_data(
                    db_conversation,
                    has_active_generation=has_busy,
                )
        except SQLAlchemyError as e:
            logger.error(
                "Failed to find conversation by origin "
                f"owner_user_id={owner_user_id} origin_type={origin_type} origin_id={origin_id}: {e}"
            )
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
                has_busy = await self._conversation_has_active_agent_run(
                    session,
                    conversation_id,
                )
                return self._conversation_to_data(
                    db_conversation,
                    has_active_generation=has_busy,
                )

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
                    WHERE id = :conversation_id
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

    async def set_scoped_conversation_metadata(
        self,
        conversation_id: str,
        collection_key: str,
        scope_key: str,
        value: dict[str, Any],
    ) -> None:
        """Atomically set metadata[collection_key][scope_key] on a conversation."""
        value_json = json.dumps(value)
        try:
            async with self.async_session_factory() as session:
                stmt = text(
                    """
                    UPDATE conversations
                    SET extra_metadata = (
                        COALESCE(extra_metadata::jsonb, '{}'::jsonb)
                        || jsonb_build_object(
                            CAST(:collection_key AS text),
                            COALESCE(
                                extra_metadata::jsonb -> CAST(:collection_key AS text),
                                '{}'::jsonb
                            )
                            || jsonb_build_object(CAST(:scope_key AS text), CAST(:value_json AS jsonb))
                        )
                    )::jsonb,
                    updated_at = :updated_at
                    WHERE id = :conversation_id
                    """
                )
                await session.execute(
                    stmt,
                    {
                        "conversation_id": conversation_id,
                        "collection_key": collection_key,
                        "scope_key": scope_key,
                        "value_json": value_json,
                        "updated_at": utc_now_naive(),
                    },
                )
                await session.commit()
        except SQLAlchemyError as e:
            logger.error(
                f"Failed to set scoped conversation metadata for conversation_id={conversation_id}: {e}",
                exc_info=True,
            )
            raise

    async def clear_scoped_conversation_metadata(
        self,
        conversation_id: str,
        collection_key: str,
        scope_key: str,
    ) -> None:
        """Atomically remove metadata[collection_key][scope_key] from a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = text(
                    """
                    UPDATE conversations
                    SET extra_metadata = (
                        COALESCE(extra_metadata::jsonb, '{}'::jsonb)
                        || jsonb_build_object(
                            CAST(:collection_key AS text),
                            COALESCE(
                                extra_metadata::jsonb -> CAST(:collection_key AS text),
                                '{}'::jsonb
                            ) - CAST(:scope_key AS text)
                        )
                    )::jsonb,
                    updated_at = :updated_at
                    WHERE id = :conversation_id
                    """
                )
                await session.execute(
                    stmt,
                    {
                        "conversation_id": conversation_id,
                        "collection_key": collection_key,
                        "scope_key": scope_key,
                        "updated_at": utc_now_naive(),
                    },
                )
                await session.commit()
        except SQLAlchemyError as e:
            logger.error(
                f"Failed to clear scoped conversation metadata for conversation_id={conversation_id}: {e}",
                exc_info=True,
            )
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
                    )::jsonb,
                    updated_at = :updated_at
                    WHERE id = :conversation_id
                      AND (
                        (
                            :expected_updated_at IS NULL
                            AND COALESCE(
                                jsonb_typeof(
                                    COALESCE(extra_metadata::jsonb, '{}'::jsonb) -> 'llm_memory_checkpoint'
                                ),
                                'null'
                            ) = 'null'
                        )
                        OR (
                            :expected_updated_at IS NOT NULL
                            AND COALESCE(
                                extra_metadata::jsonb -> 'llm_memory_checkpoint' ->> 'updated_at', ''
                            ) = :expected_updated_at
                        )
                      )
                    RETURNING id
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
            logger.error(f"Failed CAS update for memory checkpoint conversation_id={conversation_id}: {e}")
            raise

    async def compare_and_set_scoped_memory_checkpoint(
        self,
        conversation_id: str,
        scope_key: str,
        checkpoint: dict[str, Any],
        expected_updated_at: str | None,
    ) -> bool:
        """
        Atomically compare-and-set one scoped memory checkpoint inside conversation metadata.
        """
        checkpoint_json = json.dumps(checkpoint)
        try:
            async with self.async_session_factory() as session:
                stmt = text(
                    """
                    UPDATE conversations
                    SET extra_metadata = (
                        COALESCE(extra_metadata::jsonb, '{}'::jsonb)
                        || jsonb_build_object(
                            'llm_scoped_memory_checkpoints',
                            COALESCE(
                                extra_metadata::jsonb -> 'llm_scoped_memory_checkpoints',
                                '{}'::jsonb
                            )
                            || jsonb_build_object(CAST(:scope_key AS text), CAST(:checkpoint_json AS jsonb))
                        )
                    )::jsonb,
                    updated_at = :updated_at
                    WHERE id = :conversation_id
                      AND (
                        (
                            :expected_updated_at IS NULL
                            AND COALESCE(
                                jsonb_typeof(
                                    COALESCE(
                                        extra_metadata::jsonb -> 'llm_scoped_memory_checkpoints',
                                        '{}'::jsonb
                                    ) -> CAST(:scope_key AS text)
                                ),
                                'null'
                            ) = 'null'
                        )
                        OR (
                            :expected_updated_at IS NOT NULL
                            AND COALESCE(
                                extra_metadata::jsonb
                                    -> 'llm_scoped_memory_checkpoints'
                                    -> CAST(:scope_key AS text)
                                    ->> 'updated_at',
                                ''
                            ) = :expected_updated_at
                        )
                      )
                    RETURNING id
                    """
                )
                result = await session.execute(
                    stmt,
                    {
                        "conversation_id": conversation_id,
                        "scope_key": scope_key,
                        "checkpoint_json": checkpoint_json,
                        "expected_updated_at": expected_updated_at,
                        "updated_at": utc_now_naive(),
                    },
                )
                row = result.first()
                await session.commit()
                return row is not None
        except SQLAlchemyError as e:
            logger.error(f"Failed CAS update for scoped memory checkpoint conversation_id={conversation_id}: {e}")
            raise

    async def list_conversations(
        self,
        user_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        agent_id: str | None = None,
        origin_type: str | None = None,
        context_ref_filter: dict[str, str] | None = None,
        exclude_origin_type: str | None = None,
        attention_status: str | None = None,
        attention_user_id: str | None = None,
    ) -> list[ConversationData]:
        """List conversations with pagination, optionally filtered by grant-visible user."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Conversation).where(
                    *self._conversation_list_filters(
                        user_id=user_id,
                        agent_id=agent_id,
                        origin_type=origin_type,
                        context_ref_filter=context_ref_filter,
                        exclude_origin_type=exclude_origin_type,
                        attention_status=attention_status,
                        attention_user_id=attention_user_id,
                    )
                )

                stmt = stmt.order_by(desc(Conversation.updated_at)).limit(limit).offset(offset)
                result = await session.execute(stmt)
                conversations = result.scalars().all()

                return await self._list_conversation_data_with_run_flags(
                    session,
                    conversations,
                    attention_user_id=attention_user_id,
                )

        except SQLAlchemyError as e:
            logger.error(f"Failed to list conversations: {e}")
            raise

    async def count_conversations(
        self,
        user_id: str | None = None,
        agent_id: str | None = None,
        origin_type: str | None = None,
        context_ref_filter: dict[str, str] | None = None,
        exclude_origin_type: str | None = None,
        attention_status: str | None = None,
        attention_user_id: str | None = None,
    ) -> int:
        """Count conversations matching list_conversations filters."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(func.count())
                    .select_from(Conversation)
                    .where(
                        *self._conversation_list_filters(
                            user_id=user_id,
                            agent_id=agent_id,
                            origin_type=origin_type,
                            context_ref_filter=context_ref_filter,
                            exclude_origin_type=exclude_origin_type,
                            attention_status=attention_status,
                            attention_user_id=attention_user_id,
                        )
                    )
                )
                return int((await session.scalar(stmt)) or 0)
        except SQLAlchemyError as e:
            logger.error(f"Failed to count conversations: {e}")
            raise

    async def conversation_attention_statuses(
        self,
        conversation_ids: Sequence[str],
        *,
        user_id: str | None = None,
    ) -> dict[str, str]:
        """Return priority active attention statuses for conversations."""
        if not conversation_ids:
            return {}
        try:
            async with self.async_session_factory() as session:
                return await self._conversation_attention_statuses(
                    session,
                    list(dict.fromkeys(conversation_ids)),
                    user_id=user_id,
                )
        except SQLAlchemyError as e:
            logger.error(f"Failed to load conversation attention statuses: {e}")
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

    async def list_conversation_grants(self, conversation_id: str) -> list[ConversationGrantData]:
        """List active access grants for a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ConversationGrant)
                    .where(
                        ConversationGrant.conversation_id == conversation_id,
                        ConversationGrant.revoked_at.is_(None),
                    )
                    .order_by(ConversationGrant.created_at.asc())
                )
                result = await session.execute(stmt)
                return [self._conversation_grant_to_data(grant) for grant in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list conversation grants for {conversation_id}: {e}")
            raise

    async def upsert_conversation_grant(self, grant: ConversationGrantData) -> ConversationGrantData:
        """Create or update an active conversation grant."""
        grantee_type, grantee_id, access_level = validate_conversation_grant_values(
            grant.grantee_type,
            grant.grantee_id,
            grant.access_level,
        )
        grant_source = validate_conversation_grant_source(grant.grant_source)
        now = utc_now_naive()
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ConversationGrant)
                    .where(
                        ConversationGrant.conversation_id == grant.conversation_id,
                        ConversationGrant.grantee_type == grantee_type,
                        ConversationGrant.grantee_id == grantee_id,
                    )
                    .order_by(
                        ConversationGrant.revoked_at.asc().nullsfirst(),
                        desc(ConversationGrant.updated_at),
                    )
                    .limit(1)
                )
                db_grant = (await session.execute(stmt)).scalar_one_or_none()
                if db_grant is None:
                    db_grant = ConversationGrant(
                        id=grant.id or self._grant_id(grant.conversation_id, grantee_type, grantee_id),
                        conversation_id=grant.conversation_id,
                        grantee_type=grantee_type,
                        grantee_id=grantee_id,
                        access_level=access_level,
                        grant_source=grant_source,
                        granted_by_user_id=grant.granted_by_user_id,
                        created_at=grant.created_at or now,
                        updated_at=grant.updated_at or now,
                    )
                    session.add(db_grant)
                else:
                    if db_grant.grant_source == CONVERSATION_OWNER_GRANT_SOURCE or db_grant.access_level == "owner":
                        raise ValueError("Owner grants cannot be changed through conversation grant upserts")
                    db_grant.access_level = access_level
                    db_grant.grant_source = grant_source
                    db_grant.granted_by_user_id = grant.granted_by_user_id
                    db_grant.revoked_at = None
                    db_grant.updated_at = now
                await session.commit()
                return self._conversation_grant_to_data(db_grant)
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert conversation grant for {grant.conversation_id}: {e}")
            raise

    async def replace_conversation_context_refs(
        self,
        conversation_id: str,
        refs: Sequence[ConversationContextRefData],
    ) -> list[ConversationContextRefData]:
        """Replace a conversation's context refs with the provided exact set."""
        now = utc_now_naive()
        desired_refs = dedupe_conversation_context_refs(refs)
        desired_by_key: dict[tuple[str, str, str, str], ConversationContextRefData] = {}
        for ref in desired_refs:
            relationship = ref.relationship
            desired_by_key[(ref.ref_system, ref.ref_type, ref.ref_id, relationship)] = ref.model_copy(
                update={"conversation_id": conversation_id, "relationship": relationship}
            )

        try:
            async with self.async_session_factory() as session:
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

                await session.commit()
                return [self._conversation_context_ref_to_data(db_ref) for db_ref in persisted_refs]
        except SQLAlchemyError as e:
            logger.error(f"Failed to replace conversation context refs for {conversation_id}: {e}")
            raise

    async def revoke_conversation_grant(self, conversation_id: str, grant_id: str) -> bool:
        """Soft-revoke an active conversation grant."""
        try:
            async with self.async_session_factory() as session:
                db_grant = await session.get(ConversationGrant, grant_id)
                if db_grant is None or db_grant.conversation_id != conversation_id or db_grant.revoked_at is not None:
                    return False
                db_grant.revoked_at = utc_now_naive()
                db_grant.updated_at = db_grant.revoked_at
                await session.commit()
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to revoke conversation grant {grant_id} for {conversation_id}: {e}")
            raise

    async def reserve_conversation_part_seq_block(
        self,
        conversation_id: str,
        block_size: int,
        *,
        session: AsyncSession | None = None,
    ) -> int:
        """Atomically reserve a contiguous seq block for a conversation."""
        if type(block_size) is not int:
            raise ValueError("block_size must be an integer")
        if block_size <= 0:
            raise ValueError("block_size must be > 0")

        async def _reserve(active_session: AsyncSession, *, commit: bool) -> int:
            stmt = text(
                """
                UPDATE conversations
                SET next_conversation_part_seq = next_conversation_part_seq + :block_size
                WHERE id = :conversation_id
                RETURNING next_conversation_part_seq - :block_size AS start_seq
                """
            )
            result = await active_session.execute(
                stmt,
                {"conversation_id": conversation_id, "block_size": block_size},
            )
            row = result.first()
            if row is None:
                raise ValueError(f"Conversation not found: {conversation_id}")
            if commit:
                await active_session.commit()
            return int(row.start_seq)

        try:
            if session is not None:
                return await _reserve(session, commit=False)
            async with self.async_session_factory() as session:
                return await _reserve(session, commit=True)
        except SQLAlchemyError as e:
            logger.error(f"Failed to reserve seq block for conversation {conversation_id}: {e}")
            raise

    async def repair_conversation_part_seq_counter(
        self,
        conversation_id: str,
        *,
        session: AsyncSession | None = None,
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

        async def _repair(active_session: AsyncSession, *, commit: bool) -> int:
            result = await active_session.execute(stmt, {"conversation_id": conversation_id})
            row = result.first()
            if row is None:
                raise ValueError(f"Conversation not found: {conversation_id}")
            if commit:
                await active_session.commit()
            return int(row.next_conversation_part_seq)

        try:
            if session is not None:
                return await _repair(session, commit=False)
            async with self.async_session_factory() as session:
                return await _repair(session, commit=True)
        except SQLAlchemyError as e:
            logger.error(f"Failed to repair seq counter for conversation {conversation_id}: {e}")
            raise

    # Conversation run operations
    async def create_conversation_run(self, run: ConversationRunData) -> ConversationRunData:
        """Create a durable root execution lifecycle row."""
        try:
            async with self.async_session_factory() as session:
                db_run = ConversationRun(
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
                )
                session.add(db_run)
                await session.commit()
                return self._conversation_run_to_data(db_run)
        except SQLAlchemyError as e:
            logger.error(f"Failed to create conversation run {run.id}: {e}")
            raise

    async def get_conversation_run(self, run_id: str) -> ConversationRunData | None:
        """Get a conversation run by ID."""
        try:
            async with self.async_session_factory() as session:
                db_run = await session.get(ConversationRun, run_id)
                return self._conversation_run_to_data(db_run) if db_run else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation run {run_id}: {e}")
            raise

    async def update_conversation_run(self, run_id: str, updates: dict[str, Any]) -> ConversationRunData | None:
        """Update a conversation run."""
        try:
            async with self.async_session_factory() as session:
                db_run = await session.get(ConversationRun, run_id)
                if not db_run:
                    return None

                self._apply_updates(db_run, updates)
                now = utc_now_naive()
                db_run.updated_at = now
                if db_run.status in CONVERSATION_RUN_TERMINAL_STATUSES and db_run.completed_at is None:
                    db_run.completed_at = now

                await session.commit()
                return self._conversation_run_to_data(db_run)
        except SQLAlchemyError as e:
            logger.error(f"Failed to update conversation run {run_id}: {e}")
            raise

    async def list_conversation_runs(
        self,
        conversation_id: str,
        *,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        message_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ConversationRunData]:
        """List runs for a conversation, newest first."""
        try:
            statuses_tuple = tuple(statuses) if statuses is not None else None
            if statuses_tuple == ():
                return []
            async with self.async_session_factory() as session:
                stmt = select(ConversationRun).where(ConversationRun.conversation_id == conversation_id)
                if status:
                    stmt = stmt.where(ConversationRun.status == status)
                if statuses_tuple is not None:
                    stmt = stmt.where(ConversationRun.status.in_(statuses_tuple))
                if message_id is not None:
                    stmt = stmt.where(ConversationRun.message_id == message_id)
                stmt = stmt.order_by(desc(ConversationRun.updated_at)).limit(limit).offset(offset)
                result = await session.execute(stmt)
                return [self._conversation_run_to_data(run) for run in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list conversation runs for {conversation_id}: {e}")
            raise

    async def get_conversation_run_by_root_call_id(self, root_call_id: str) -> ConversationRunData | None:
        """Lookup a conversation run by its ``root_call_id``."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ConversationRun)
                    .where(ConversationRun.root_call_id == root_call_id)
                    .order_by(desc(ConversationRun.started_at))
                    .limit(1)
                )
                result = await session.execute(stmt)
                db_run = result.scalar_one_or_none()
                return self._conversation_run_to_data(db_run) if db_run else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation run for root_call_id {root_call_id}: {e}")
            raise

    async def count_conversation_runs(
        self,
        conversation_id: str,
        *,
        status: str | None = None,
    ) -> int:
        """Count runs matching the same filters as ``list_conversation_runs``.

        Used by the API layer to populate ``total`` in paginated responses
        without paying for a full row read.
        """
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(func.count())
                    .select_from(ConversationRun)
                    .where(ConversationRun.conversation_id == conversation_id)
                )
                if status:
                    stmt = stmt.where(ConversationRun.status == status)
                return int((await session.execute(stmt)).scalar_one())
        except SQLAlchemyError as e:
            logger.error(f"Failed to count conversation runs for {conversation_id}: {e}")
            raise

    async def list_all_conversation_runs(
        self,
        *,
        status: str | None = None,
        since: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ConversationRunData]:
        """List runs across tenant conversations, newest first."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(ConversationRun).order_by(desc(ConversationRun.updated_at)).limit(limit).offset(offset)
                if status:
                    stmt = stmt.where(ConversationRun.status == status)
                if since is not None:
                    stmt = stmt.where(ConversationRun.started_at >= since)
                result = await session.execute(stmt)
                return [self._conversation_run_to_data(run) for run in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list tenant conversation runs: {e}")
            raise

    async def count_all_conversation_runs(
        self,
        *,
        status: str | None = None,
        since: datetime | None = None,
    ) -> int:
        """Count runs across tenant conversations."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(func.count()).select_from(ConversationRun)
                if status:
                    stmt = stmt.where(ConversationRun.status == status)
                if since is not None:
                    stmt = stmt.where(ConversationRun.started_at >= since)
                return int((await session.execute(stmt)).scalar_one())
        except SQLAlchemyError as e:
            logger.error(f"Failed to count tenant conversation runs: {e}")
            raise

    # Conversation marker operations
    async def create_conversation_marker(self, marker: ConversationMarkerData) -> ConversationMarkerData:
        """Create a conversation marker."""
        try:
            async with self.async_session_factory() as session:
                db_marker = ConversationMarker(
                    id=marker.id,
                    conversation_id=marker.conversation_id,
                    user_id=marker.user_id,
                    kind=marker.kind,
                    state=marker.state,
                    source_type=marker.source_type,
                    source_id=marker.source_id,
                    severity=marker.severity,
                    value=marker.value,
                    created_at=marker.created_at,
                    updated_at=marker.updated_at,
                    resolved_at=marker.resolved_at,
                )
                session.add(db_marker)
                await session.commit()
                return self._conversation_marker_to_data(db_marker)
        except SQLAlchemyError as e:
            logger.error(f"Failed to create conversation marker {marker.id}: {e}")
            raise

    async def get_conversation_marker(self, marker_id: str) -> ConversationMarkerData | None:
        """Get a conversation marker by ID."""
        try:
            async with self.async_session_factory() as session:
                db_marker = await session.get(ConversationMarker, marker_id)
                return self._conversation_marker_to_data(db_marker) if db_marker else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation marker {marker_id}: {e}")
            raise

    async def update_conversation_marker(
        self,
        marker_id: str,
        updates: dict[str, Any],
    ) -> ConversationMarkerData | None:
        """Update a conversation marker."""
        try:
            async with self.async_session_factory() as session:
                db_marker = await session.get(ConversationMarker, marker_id)
                if not db_marker:
                    return None

                if "value" in updates and not isinstance(updates["value"], dict):
                    raise ValueError("Conversation marker value must be a JSON object")
                self._apply_updates(db_marker, updates)
                db_marker.updated_at = utc_now_naive()
                if db_marker.state == "resolved" and db_marker.resolved_at is None:
                    db_marker.resolved_at = db_marker.updated_at

                await session.commit()
                return self._conversation_marker_to_data(db_marker)
        except SQLAlchemyError as e:
            logger.error(f"Failed to update conversation marker {marker_id}: {e}")
            raise

    async def resolve_conversation_marker(self, marker_id: str) -> ConversationMarkerData | None:
        """Resolve a conversation marker."""
        now = utc_now_naive()
        return await self.update_conversation_marker(
            marker_id,
            {
                "state": "resolved",
                "resolved_at": now,
                "updated_at": now,
            },
        )

    @staticmethod
    def _marker_filter_clauses(
        *,
        conversation_id: str,
        user_id: str | None,
        kind: str | None,
        state: str | None,
    ) -> list[Any]:
        """Build the WHERE clauses shared by ``list_conversation_markers`` and
        ``count_conversation_markers``. Keeping the filter shape in one place
        means a count query never disagrees with the list query it's paired
        with."""
        clauses: list[Any] = [ConversationMarker.conversation_id == conversation_id]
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

    async def list_conversation_markers(
        self,
        conversation_id: str,
        *,
        user_id: str | None = None,
        kind: str | None = None,
        state: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ConversationMarkerData]:
        """List markers for a conversation."""
        try:
            async with self.async_session_factory() as session:
                clauses = self._marker_filter_clauses(
                    conversation_id=conversation_id,
                    user_id=user_id,
                    kind=kind,
                    state=state,
                )
                stmt = (
                    select(ConversationMarker)
                    .where(*clauses)
                    .order_by(desc(ConversationMarker.updated_at))
                    .limit(limit)
                    .offset(offset)
                )
                result = await session.execute(stmt)
                return [self._conversation_marker_to_data(marker) for marker in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list conversation markers for {conversation_id}: {e}")
            raise

    async def count_conversation_markers(
        self,
        conversation_id: str,
        *,
        user_id: str | None = None,
        kind: str | None = None,
        state: str | None = None,
    ) -> int:
        """Count markers matching the same filters as ``list_conversation_markers``."""
        try:
            async with self.async_session_factory() as session:
                clauses = self._marker_filter_clauses(
                    conversation_id=conversation_id,
                    user_id=user_id,
                    kind=kind,
                    state=state,
                )
                stmt = select(func.count()).select_from(ConversationMarker).where(*clauses)
                return int((await session.execute(stmt)).scalar_one())
        except SQLAlchemyError as e:
            logger.error(f"Failed to count conversation markers for {conversation_id}: {e}")
            raise

    # Conversation Parts operations
    def _conversation_part_model_from_data(self, part: ConversationPartData) -> ConversationPart:
        return ConversationPart(
            id=part.id,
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
            feedback=part.feedback,
            feedback_updated_at=part.feedback_updated_at,
        )

    async def _touch_conversation_for_part(self, session: AsyncSession, part: ConversationPartData) -> None:
        is_visible = is_user_visible_part(
            part.part_type,
            parent_call_id=part.parent_call_id,
            extra_metadata=part.extra_metadata,
        )
        # ``GREATEST`` clamps both timestamps monotonically — two concurrent
        # inserts that capture ``now`` in Python may commit in the opposite
        # order, and a naked SET would let the later commit drag
        # ``last_message_at`` / ``updated_at`` backwards. ``COALESCE`` covers
        # the row-with-NULL case (no prior bump) so the first writer wins.
        await session.execute(
            text(
                "UPDATE conversations "
                "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now), "
                "    last_message_at = CASE "
                "        WHEN :is_visible "
                "        THEN GREATEST(COALESCE(last_message_at, 'epoch'::timestamp), :now) "
                "        ELSE last_message_at "
                "    END, "
                "    replay_version = replay_version + 1 "
                "WHERE id = :conversation_id"
            ),
            {
                "now": utc_now_naive(),
                "is_visible": is_visible,
                "conversation_id": part.conversation_id,
            },
        )

    async def _touch_conversation_for_artifact(self, session: AsyncSession, conversation_id: str) -> None:
        """Bump durable stream/replay cursors after an artifact row changes."""
        await session.execute(
            text(
                "UPDATE conversations "
                "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now), "
                "    replay_version = replay_version + 1 "
                "WHERE id = :conversation_id"
            ),
            {"now": utc_now_naive(), "conversation_id": conversation_id},
        )

    async def _upsert_system_events_or_touch(
        self,
        session: AsyncSession,
        *,
        conversation_id: str,
        system_events: Sequence[dict[str, Any]],
    ) -> None:
        if system_events:
            await self._upsert_system_event_parts(
                session,
                conversation_id=conversation_id,
                system_events=system_events,
            )
        else:
            await self._touch_conversation_for_artifact(session, conversation_id)

    @staticmethod
    async def _build_system_events(
        builder: Callable[..., Awaitable[Sequence[dict[str, Any]]] | Sequence[dict[str, Any]]] | None,
        *args: Any,
    ) -> Sequence[dict[str, Any]]:
        if builder is None:
            return ()
        result = builder(*args)
        if isawaitable(result):
            return await result
        return result

    @staticmethod
    def _raise_if_artifact_version_mismatch(
        db_artifact: ArtifactInstance,
        artifact_id: str,
        expected_version: int | None,
    ) -> None:
        if expected_version is None:
            return
        stored = db_artifact.content
        stored_ver = stored.get("version") if isinstance(stored, dict) else None
        if stored_ver != expected_version:
            raise ValueError(
                f"Optimistic lock failed: artifact {artifact_id} version is "
                f"{stored_ver!r}, expected {expected_version} (concurrent update?)"
            )

    async def _create_conversation_part_in_session(
        self,
        session: AsyncSession,
        part: ConversationPartData,
        *,
        commit: bool,
    ) -> ConversationPartData:
        db_part = self._conversation_part_model_from_data(part)
        session.add(db_part)
        await self._touch_conversation_for_part(session, part)
        if commit:
            await session.commit()
        else:
            await session.flush()
        return self._conversation_part_to_data(db_part)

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
        """
        try:
            if session is not None:
                return await self._create_conversation_part_in_session(session, part, commit=False)
            async with self.async_session_factory() as session:
                return await self._create_conversation_part_in_session(session, part, commit=True)
        except IntegrityError as e:
            # PK collisions (outbox idempotent retry) and FK violations
            # (missing conversation) are both absorbed by the upstream
            # outbox handler so the row DELETEs cleanly. DEBUG, not ERROR
            # — a per-row stack trace flooded logs whenever a crashed
            # stream left behind dead outbox rows.
            logger.debug(f"Integrity error creating conversation part {part.id}: {e}")
            raise
        except SQLAlchemyError as e:
            logger.error(f"Failed to create conversation part {part.id}: {e}")
            raise

    async def create_conversation_part_with_attachments(
        self,
        part: ConversationPartData,
        attachment_ids: Sequence[str],
    ) -> ConversationPartData:
        """Create a conversation part and link uploaded attachments atomically."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    select(Attachment).where(Attachment.id.in_(attachment_ids)).with_for_update()
                )
                attachments_by_id = {attachment.id: attachment for attachment in result.scalars().all()}
                unlinked_ids = [
                    attachment_id
                    for attachment_id in attachment_ids
                    if attachment_id not in attachments_by_id
                    or _attachment_link_conflicts(
                        attachments_by_id[attachment_id],
                        part_id=part.id,
                        conversation_id=part.conversation_id,
                    )
                ]
                if unlinked_ids:
                    raise AttachmentLinkingError(unlinked_ids)

                db_part = self._conversation_part_model_from_data(part)
                session.add(db_part)
                await self._touch_conversation_for_part(session, part)
                # The attachment FK targets this row; flush before mutating attachments
                # so SQLAlchemy cannot emit attachment UPDATEs before the part INSERT.
                await session.flush()

                for attachment_id in attachment_ids:
                    attachment = attachments_by_id[attachment_id]
                    attachment.part_id = part.id
                    if attachment.conversation_id is None:
                        attachment.conversation_id = part.conversation_id

                await session.commit()
                return self._conversation_part_to_data(db_part)
        except IntegrityError as e:
            logger.debug(f"Integrity error creating conversation part {part.id} with attachments: {e}")
            raise
        except AttachmentLinkingError:
            raise
        except SQLAlchemyError as e:
            logger.error(f"Failed to create conversation part {part.id} with attachments: {e}")
            raise

    async def update_conversation_part(
        self,
        part_id: str,
        updates: dict[str, Any],
        *,
        touch_conversation: bool = False,
        bump_replay_version: bool = True,
    ) -> ConversationPartData | None:
        """Update an existing conversation part record."""
        try:
            async with self.async_session_factory() as session:
                db_part = await session.get(ConversationPart, part_id)
                if not db_part:
                    logger.debug(f"Conversation part {part_id} not found")
                    return None
                await session.execute(
                    text("SELECT id FROM conversations WHERE id = :conversation_id FOR UPDATE"),
                    {"conversation_id": db_part.conversation_id},
                )

                for key, value in updates.items():
                    column = self._FIELD_TO_COLUMN.get(key, key)
                    if not hasattr(db_part, column):
                        raise ValueError(f"Unknown conversation part update field {key!r}")
                    setattr(db_part, column, self._conversation_part_update_value(column, value))

                if updates.get("status") in ["completed", "failed", "cancelled"] and not db_part.completed_at:
                    db_part.completed_at = utc_now_naive()
                if touch_conversation:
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
                    replay_clause = ", replay_version = replay_version + 1" if bump_replay_version else ""
                    await session.execute(
                        text(
                            "UPDATE conversations "
                            "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now), "
                            "    last_message_at = CASE "
                            "        WHEN :is_visible "
                            "        THEN GREATEST(COALESCE(last_message_at, 'epoch'::timestamp), :now) "
                            "        ELSE last_message_at "
                            f"    END{replay_clause} "
                            "WHERE id = :conversation_id"
                        ),
                        {
                            "now": utc_now_naive(),
                            "is_visible": is_visible,
                            "conversation_id": db_part.conversation_id,
                        },
                    )
                elif bump_replay_version:
                    await session.execute(
                        text(
                            "UPDATE conversations SET replay_version = replay_version + 1 WHERE id = :conversation_id"
                        ),
                        {"conversation_id": db_part.conversation_id},
                    )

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
        response_updates: dict[str, Any],
        session: AsyncSession | None = None,
    ) -> ConversationPartData | None:
        """Apply request UPDATE + response UPSERT in a single transaction.

        Wrapping the request UPDATE and the response INSERT/UPDATE in one
        session makes completion all-or-nothing: a connection drop between
        the two operations can't leave the request marked ``completed``
        with no matching response.
        """

        def _apply_part_updates(row: ConversationPart, updates: dict[str, Any]) -> None:
            for key, value in updates.items():
                if not hasattr(row, key):
                    continue
                setattr(row, key, self._conversation_part_update_value(key, value))

        async def _complete(active_session: AsyncSession, *, commit: bool) -> ConversationPartData | None:
            conversation_id_result = await active_session.execute(
                select(ConversationPart.conversation_id).where(ConversationPart.id == request_part_id)
            )
            request_conversation_id = conversation_id_result.scalar_one_or_none()
            if request_conversation_id is None:
                return None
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
                return self._conversation_part_to_data(response_row) if response_row is not None else None

            request_values = dict(request_updates)
            response_values = dict(response_updates)

            completed_at = response_values.get("completed_at") or request_values.get("completed_at")
            if completed_at is None:
                completed_at = utc_now_naive()
            elif not isinstance(completed_at, datetime):
                raise ValueError("Execution completion completed_at must be a datetime")

            if "completed_at" not in request_values:
                request_values["completed_at"] = completed_at
            if "completed_at" not in response_values:
                response_values["completed_at"] = completed_at

            duration_ms = response_values.get("duration_ms", request_values.get("duration_ms"))
            started_at = request_row.started_at
            if duration_ms is None and isinstance(started_at, datetime):
                duration_ms = int((completed_at - started_at).total_seconds() * 1000)
            if duration_ms is not None:
                request_values["duration_ms"] = duration_ms
                response_values["duration_ms"] = duration_ms

            response_row = await active_session.get(ConversationPart, response_part_id)
            if "seq" in response_values:
                self._conversation_part_update_value("seq", response_values["seq"])
                response_seq = response_values["seq"]
            else:
                response_seq = None
            if response_row is None and response_seq is None:
                reserved_seq_result = await active_session.execute(
                    text(
                        """
                        UPDATE conversations
                        SET next_conversation_part_seq = next_conversation_part_seq + 1
                        WHERE id = :conversation_id
                        RETURNING next_conversation_part_seq - 1 AS seq
                        """
                    ),
                    {"conversation_id": request_row.conversation_id},
                )
                reserved_seq_row = reserved_seq_result.first()
                if reserved_seq_row is None:
                    raise ValueError(f"Conversation not found: {request_row.conversation_id}")
                response_seq = int(reserved_seq_row.seq)
                response_values["seq"] = response_seq

            _apply_part_updates(request_row, request_values)
            terminal_status = request_values.get("status") in ("completed", "failed", "cancelled")
            if terminal_status and request_row.completed_at is None:
                request_row.completed_at = completed_at

            response_terminal_status = response_values.get("status") in (
                "completed",
                "failed",
                "cancelled",
            )
            if response_row is not None:
                _apply_part_updates(response_row, response_values)
                if request_row.replaced_at is not None and response_row.replaced_at is None:
                    response_row.replaced_at = request_row.replaced_at
                if response_terminal_status and response_row.completed_at is None:
                    response_row.completed_at = completed_at
            else:
                if not isinstance(response_seq, int):
                    raise ValueError("Execution response seq must be an int")
                response_row = ConversationPart(
                    id=response_part_id,
                    conversation_id=request_row.conversation_id,
                    part_type=response_part_type_for_request(request_row.part_type),
                    seq=response_seq,
                    content=None,
                    enrichment_data=None,
                    call_id=request_row.call_id,
                    parent_call_id=request_row.parent_call_id,
                    root_call_id=request_row.root_call_id,
                    tool_name=request_row.tool_name,
                    input_data=None,
                    output_data=None,
                    error_info=None,
                    status=response_values.get("status"),
                    started_at=completed_at,
                    completed_at=None,
                    duration_ms=None,
                    replaced_at=request_row.replaced_at,
                    display_metadata={},
                    extra_metadata={},
                    feedback=None,
                    feedback_updated_at=None,
                )
                _apply_part_updates(response_row, response_values)
                if response_terminal_status and response_row.completed_at is None:
                    _apply_part_updates(response_row, {"completed_at": completed_at})
                active_session.add(response_row)

            # Bump parent conversation's ``updated_at`` so the sidebar
            # sort + change detection see the tool completion. Tool /
            # sub-agent responses are never user-visible, so
            # ``last_message_at`` is intentionally left alone — that
            # column drives the SPA's unread blue-dot.
            await active_session.execute(
                text(
                    "UPDATE conversations "
                    "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now), "
                    "    replay_version = replay_version + 1 "
                    "WHERE id = :conversation_id"
                ),
                {"now": utc_now_naive(), "conversation_id": request_row.conversation_id},
            )

            if commit:
                await active_session.commit()
            else:
                await active_session.flush()
            return self._conversation_part_to_data(response_row)

        try:
            if session is not None:
                return await _complete(session, commit=False)
            async with self.async_session_factory() as session:
                return await _complete(session, commit=True)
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
        part_type: str | None = None,
        root_call_id: str | None = None,
        include_replaced: bool = False,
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
            part_type: If provided, only return parts with this exact type.
            root_call_id: If provided, only return parts for this root call.
            include_replaced: If true, bypass the active-view filter and
                return rows whose turn has been superseded. Cancellation
                cares about runtime execution state regardless of UI
                visibility — replaced rows still in ``running`` /
                ``processing`` need their cancel tokens flipped.
        """
        try:
            async with self.async_session_factory() as session:
                stmt = select(ConversationPart).where(
                    ConversationPart.conversation_id == conversation_id,
                )
                if not include_replaced:
                    stmt = stmt.where(active_parts_filter())
                if min_seq is not None:
                    # Strict greater: ``min_seq = max_covered_seq``, so
                    # ``>=`` would re-return the boundary part — duplicating
                    # the last summarised part in the checkpoint window and
                    # always falling the rebuilder through to a full rebuild.
                    stmt = stmt.where(ConversationPart.seq > min_seq)
                if part_type is not None:
                    stmt = stmt.where(ConversationPart.part_type == part_type)
                if root_call_id is not None:
                    stmt = stmt.where(ConversationPart.root_call_id == root_call_id)
                if parent_call_id != "__unset__":
                    if parent_call_id is None:
                        stmt = stmt.where(ConversationPart.parent_call_id.is_(None))
                    else:
                        stmt = stmt.where(ConversationPart.parent_call_id == parent_call_id)
                stmt = stmt.order_by(
                    ConversationPart.seq,
                    ConversationPart.started_at,
                    ConversationPart.id,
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

    async def list_conversation_message_parts(
        self,
        conversation_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ConversationPartData], int]:
        """List flat user/assistant message parts with database-level pagination."""
        message_filter = and_(
            ConversationPart.conversation_id == conversation_id,
            *visible_root_message_part_filter(),
        )
        try:
            async with self.async_session_factory() as session:
                total = await session.scalar(select(func.count()).select_from(ConversationPart).where(message_filter))
                stmt = (
                    select(ConversationPart)
                    .where(message_filter)
                    .order_by(ConversationPart.seq, ConversationPart.started_at, ConversationPart.id)
                    .limit(limit)
                    .offset(offset)
                )
                result = await session.execute(stmt)
                parts = result.scalars().all()
                return [self._conversation_part_to_data(part) for part in parts], int(total or 0)
        except SQLAlchemyError as e:
            logger.error(f"Failed to list conversation messages for {conversation_id}: {e}")
            raise

    async def get_conversation_parts_stats(self, conversation_id: str) -> dict[str, Any]:
        """Get aggregate stats for a conversation's active parts in one round-trip.

        Stats describe the active conversation view: replaced parts (rows
        whose turn was superseded by a regenerate) are excluded from
        counts, max_seq, latest_time, streaming-text counts, and pending-
        execution counts. The conversation stream probe uses these stats
        to drive cursor and active-state detection, so they must reflect
        only what the user can see.
        """
        try:
            async with self.async_session_factory() as session:
                row = (
                    (
                        await session.execute(
                            text(
                                """
                            WITH active AS (
                                SELECT
                                    id,
                                    part_type,
                                    seq,
                                    started_at,
                                    status,
                                    output_data,
                                    content,
                                    extra_metadata ->> 'stream_state' AS stream_state
                                FROM conversation_parts
                                WHERE conversation_id = :conversation_id
                                  AND replaced_at IS NULL
                            ),
                            type_rows AS (
                                SELECT part_type, count(*)::int AS count, max(started_at) AS latest
                                FROM active
                                GROUP BY part_type
                            ),
                            type_summary AS (
                                SELECT
                                    COALESCE(jsonb_object_agg(part_type, count), '{}'::jsonb) AS type_counts,
                                    COALESCE(sum(count), 0)::int AS total,
                                    max(latest) AS latest_time
                                FROM type_rows
                            ),
                            aggregate_summary AS (
                                SELECT
                                    max(seq) AS max_seq,
                                    count(*) FILTER (
                                        WHERE part_type = :agent_text_type
                                          AND (status = 'streaming' OR stream_state = 'streaming')
                                    )::int AS streaming_text_count,
                                    md5(COALESCE(string_agg(
                                        concat(
                                            id,
                                            :field_separator,
                                            COALESCE(seq::text, ''),
                                            :field_separator,
                                            COALESCE(status, ''),
                                            :field_separator,
                                            COALESCE(stream_state, ''),
                                            :field_separator,
                                            octet_length(COALESCE(content, ''))::text
                                        ),
                                        :row_separator
                                        ORDER BY seq ASC, id ASC
                                    ) FILTER (
                                        WHERE part_type = :agent_text_type
                                          AND (status = 'streaming' OR stream_state = 'streaming')
                                    ), '')) AS streaming_text_signature,
                                    count(*) FILTER (
                                        WHERE part_type = ANY(CAST(:execution_request_types AS text[]))
                                          AND status = ANY(CAST(:pending_statuses AS text[]))
                                    )::int AS pending_execution_count
                                FROM active
                            ),
                            pending_summary AS (
                                SELECT COALESCE(jsonb_agg(
                                    jsonb_build_object(
                                        'id', id,
                                        'seq', seq,
                                        'status', status,
                                        'output_data', output_data
                                    )
                                    ORDER BY seq IS NULL, seq ASC, id ASC
                                ) FILTER (
                                    WHERE part_type = ANY(CAST(:execution_request_types AS text[]))
                                      AND status = ANY(CAST(:pending_statuses AS text[]))
                                ), '[]'::jsonb) AS pending_rows
                                FROM active
                            )
                            SELECT
                                type_summary.type_counts,
                                type_summary.total,
                                type_summary.latest_time,
                                aggregate_summary.max_seq,
                                aggregate_summary.streaming_text_count,
                                aggregate_summary.streaming_text_signature,
                                aggregate_summary.pending_execution_count,
                                pending_summary.pending_rows
                            FROM type_summary
                            CROSS JOIN aggregate_summary
                            CROSS JOIN pending_summary
                            """
                            ),
                            {
                                "conversation_id": conversation_id,
                                "agent_text_type": AGENT_TEXT_PART_TYPE,
                                "execution_request_types": list(EXECUTION_REQUEST_PART_TYPES),
                                "pending_statuses": list(PENDING_EXECUTION_STATUSES),
                                "field_separator": CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR,
                                "row_separator": CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR,
                            },
                        )
                    )
                    .mappings()
                    .one()
                )

                type_counts = {
                    str(part_type): int(count)
                    for part_type, count in (row["type_counts"] or {}).items()
                    if part_type is not None
                }
                streaming_text_count = int(row["streaming_text_count"] or 0)
                pending_execution_count = int(row["pending_execution_count"] or 0)
                pending_signature = None
                if pending_execution_count:
                    pending_rows = [
                        SimpleNamespace(
                            id=part.get("id"),
                            seq=part.get("seq"),
                            status=part.get("status"),
                            output_data=part.get("output_data"),
                        )
                        for part in (row["pending_rows"] or [])
                        if isinstance(part, dict)
                    ]
                    pending_signature = pending_execution_signature(pending_rows)

                return {
                    "type_counts": type_counts,
                    "total": int(row["total"] or 0),
                    "latest_time": row["latest_time"],
                    "max_seq": row["max_seq"],
                    "streaming_text_count": streaming_text_count,
                    "streaming_text_signature": row["streaming_text_signature"] if streaming_text_count else None,
                    "pending_execution_count": pending_execution_count,
                    "pending_execution_signature": pending_signature,
                }
        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation parts stats for {conversation_id}: {e}")
            raise

    async def get_conversation_stream_change_token(self, conversation_id: str) -> dict[str, Any] | None:
        """Return cheap scalar fields that change when stream change state may need a refresh."""
        try:
            async with self.async_session_factory() as session:
                row = (
                    (
                        await session.execute(
                            text(
                                "SELECT c.replay_version, c.updated_at, "
                                "       (SELECT max(cr.updated_at) FROM conversation_runs cr "
                                "        WHERE cr.conversation_id = c.id) AS runs_updated_at, "
                                "       (SELECT max(cm.updated_at) FROM conversation_markers cm "
                                "        WHERE cm.conversation_id = c.id) AS markers_updated_at "
                                "FROM conversations c WHERE c.id = :conversation_id"
                            ),
                            {"conversation_id": conversation_id},
                        )
                    )
                    .mappings()
                    .first()
                )
                return dict(row) if row is not None else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation stream change token for {conversation_id}: {e}")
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
                        ConversationPart.id,
                    )
                )
                result = await session.execute(stmt)
                parts = result.scalars().all()
                return [self._conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get parts by call_id {call_id}: {e}")
            raise

    async def get_tool_response_by_call_id(self, conversation_id: str, call_id: str) -> ConversationPartData | None:
        """Get the active tool_response part for a call_id scoped to one conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        active_parts_filter(),
                        ConversationPart.call_id == call_id,
                        ConversationPart.part_type == "tool_response",
                    )
                    .order_by(
                        ConversationPart.seq,
                        ConversationPart.started_at,
                        ConversationPart.id,
                    )
                    .limit(1)
                )
                result = await session.execute(stmt)
                part = result.scalar_one_or_none()
                return self._conversation_part_to_data(part) if part is not None else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get tool_response by call_id {call_id} conversation {conversation_id}: {e}")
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
        children before the same seq cutoff (parts whose parent_call_id is one of
        those sub-agent call_ids), ordered by seq. Used to construct scoped
        sub-agent memory.
        """
        try:
            async with self.async_session_factory() as session:
                # Find prior sub-agent invocation call_ids. Replaced parents
                # are excluded so a regenerate that supersedes a sub-agent
                # invocation does not leak its history into the next call.
                sub_agent_stmt = (
                    select(ConversationPart.call_id)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        active_parts_filter(),
                        ConversationPart.part_type == "sub_agent_request",
                        ConversationPart.tool_name == tool_name,
                        ConversationPart.seq < before_seq,
                    )
                    .order_by(
                        ConversationPart.seq,
                        ConversationPart.started_at,
                        ConversationPart.id,
                    )
                )
                result = await session.execute(sub_agent_stmt)
                prior_call_ids = [row[0] for row in result.all()]

                if not prior_call_ids:
                    return []

                # Load all children of those invocations. Replaced children
                # are filtered for the same reason as the parents above.
                children_stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        active_parts_filter(),
                        ConversationPart.parent_call_id.in_(prior_call_ids),
                        ConversationPart.seq < before_seq,
                    )
                    .order_by(
                        ConversationPart.seq,
                        ConversationPart.started_at,
                        ConversationPart.id,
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
                        active_parts_filter(),
                        ConversationPart.parent_call_id == parent_call_id,
                        ConversationPart.part_type == "user",
                        text("extra_metadata->>'injected' = 'true'"),
                    )
                    .order_by(ConversationPart.seq)
                )
                result = await session.execute(stmt)
                parts = result.scalars().all()
                if exclude_part_ids:
                    parts = [p for p in parts if p.id not in exclude_part_ids]
                return [self._conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get pending injections for {parent_call_id} in {conversation_id}: {e}")
            raise

    async def get_conversation_part(
        self,
        part_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> ConversationPartData | None:
        """Fetch a single conversation part by id, regardless of replaced_at."""
        try:
            if session is not None:
                db_part = await session.get(ConversationPart, part_id)
                return self._conversation_part_to_data(db_part) if db_part else None
            async with self.async_session_factory() as session:
                db_part = await session.get(ConversationPart, part_id)
                return self._conversation_part_to_data(db_part) if db_part else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation part {part_id}: {e}")
            raise

    async def mark_conversation_parts_replaced(
        self,
        conversation_id: str,
        from_seq: int,
        *,
        clear_metadata_keys: Sequence[str] = (),
    ) -> int:
        """Mark active parts at or above ``from_seq`` as replaced.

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
        written yet. Optionally strips JSONB metadata keys (e.g. the
        cached LLM ``last_response_id``) atomically with the cascade so a
        regenerate that fails before its assistant turn lands does not
        leave a stale response_id seeded for the next request.
        """
        now = utc_now_naive()
        try:
            async with self.async_session_factory() as session, session.begin():
                # Lock the conversations row first so concurrent regenerates
                # AND in-flight part inserts on this conversation serialize
                # against the cascade.
                await session.execute(
                    text("SELECT id FROM conversations WHERE id = :conversation_id FOR UPDATE"),
                    {"conversation_id": conversation_id},
                )
                result = await session.execute(
                    text(
                        """
                        UPDATE conversation_parts
                           SET replaced_at = :now
                         WHERE conversation_id = :conversation_id
                           AND seq >= :from_seq
                           AND replaced_at IS NULL
                        """
                    ),
                    {
                        "now": now,
                        "conversation_id": conversation_id,
                        "from_seq": int(from_seq),
                    },
                )
                rows_affected = int(result.rowcount or 0)
                if rows_affected:
                    params: dict[str, Any] = {
                        "now": now,
                        "conversation_id": conversation_id,
                    }
                    # ``ConversationData.metadata`` maps to the ``extra_metadata``
                    # JSON column on ``conversations``. The ``-`` (key-strip)
                    # operator is only defined on JSONB, so cast in/out around
                    # the subtraction chain to keep the column type stable.
                    if clear_metadata_keys:
                        inner_expr = "extra_metadata::jsonb"
                        for index, key in enumerate(clear_metadata_keys):
                            placeholder = f"metadata_key_{index}"
                            inner_expr = f"({inner_expr} - :{placeholder})"
                            params[placeholder] = key
                        metadata_assignment = f"extra_metadata = ({inner_expr})::json"
                    else:
                        metadata_assignment = None
                    set_clauses = ["replay_version = replay_version + 1", "updated_at = :now"]
                    if metadata_assignment is not None:
                        set_clauses.append(metadata_assignment)
                    update_sql = "UPDATE conversations SET " + ", ".join(set_clauses) + " WHERE id = :conversation_id"
                    await session.execute(text(update_sql), params)
                return rows_affected
        except SQLAlchemyError as e:
            logger.error(
                f"Failed to mark conversation parts replaced conversation_id={conversation_id} from_seq={from_seq}: {e}"
            )
            raise

    def _conversation_part_to_data(self, db_part: ConversationPart) -> ConversationPartData:
        return ConversationPartData(
            id=db_part.id,
            conversation_id=db_part.conversation_id,
            part_type=db_part.part_type,
            seq=db_part.seq,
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
            replaced_at=db_part.replaced_at,
            display_metadata=db_part.display_metadata,
            extra_metadata=db_part.extra_metadata,
            feedback=db_part.feedback,
            feedback_updated_at=db_part.feedback_updated_at,
        )

    # Execution metrics operations
    async def create_execution_metric(self, metric: ExecutionMetricData) -> ExecutionMetricData:
        """Create a new execution metric record."""
        try:
            async with self.async_session_factory() as session:
                db_metric = ExecutionMetric(
                    id=metric.id,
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
            logger.error(f"Failed to create execution metric {metric.id}: {e}")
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
                    func.count(ExecutionMetric.id).label("total_executions"),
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
                    id=attachment.id,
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
                    existing = await session.get(Attachment, attachment.id)
                    if existing is not None:
                        logger.debug(f"Attachment {attachment.id} already exists, returning existing")
                        return self._attachment_to_data(existing)
                    raise  # Re-raise if it wasn't a duplicate key error
                return self._attachment_to_data(db_attachment)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create attachment {attachment.id}: {e}")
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

    async def delete_attachment(self, attachment_id: str) -> bool:
        """Delete an attachment record."""
        return await self._delete_by_id(Attachment, attachment_id, "attachment")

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
                if _attachment_link_conflicts(db_attachment, part_id=part_id, conversation_id=conversation_id):
                    logger.error(
                        f"update_attachment_part: attachment already linked to another target id={attachment_id} "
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

    # ArtifactInstance operations
    async def create_artifact(self, artifact: ArtifactData) -> ArtifactData:
        """Create a new artifact record."""
        try:
            async with self.async_session_factory() as session:
                db_artifact = ArtifactInstance(
                    id=artifact.id,
                    conversation_id=artifact.conversation_id,
                    artifact_type=artifact.artifact_type,
                    content=artifact.content,
                    state=artifact.state,
                    created_by_part_id=artifact.created_by_part_id,
                    updated_by_part_id=artifact.updated_by_part_id,
                )
                session.add(db_artifact)
                await self._touch_conversation_for_artifact(session, artifact.conversation_id)
                await session.commit()
                return self._artifact_to_data(db_artifact)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create artifact {artifact.id}: {e}")
            raise

    async def create_artifact_with_system_events(
        self,
        artifact: ArtifactData,
        system_events: Sequence[dict[str, Any]],
    ) -> ArtifactData:
        """Create an artifact and its deterministic replay context in one transaction."""
        try:
            async with self.async_session_factory() as session:
                db_artifact = ArtifactInstance(
                    id=artifact.id,
                    conversation_id=artifact.conversation_id,
                    artifact_type=artifact.artifact_type,
                    content=artifact.content,
                    state=artifact.state,
                    created_by_part_id=artifact.created_by_part_id,
                    updated_by_part_id=artifact.updated_by_part_id,
                )
                session.add(db_artifact)
                await self._upsert_system_events_or_touch(
                    session,
                    conversation_id=artifact.conversation_id,
                    system_events=system_events,
                )
                await session.commit()
                return self._artifact_to_data(db_artifact)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create artifact and system events {artifact.id}: {e}")
            raise

    async def get_artifact(self, artifact_id: str) -> ArtifactData | None:
        """Get an artifact by ID."""
        try:
            async with self.async_session_factory() as session:
                db_artifact = await session.get(ArtifactInstance, artifact_id)
                return self._artifact_to_data(db_artifact) if db_artifact else None

        except SQLAlchemyError as e:
            logger.error(f"Failed to get artifact {artifact_id}: {e}")
            raise

    async def get_artifacts_by_conversation(self, conversation_id: str) -> list[ArtifactData]:
        """Get all artifacts for a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ArtifactInstance)
                    .where(ArtifactInstance.conversation_id == conversation_id)
                    .order_by(ArtifactInstance.created_at)
                )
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
                stmt = select(ArtifactInstance).where(ArtifactInstance.artifact_type == artifact_type)
                if conversation_id is not None:
                    stmt = stmt.where(ArtifactInstance.conversation_id == conversation_id)
                stmt = stmt.order_by(ArtifactInstance.created_at)
                result = await session.execute(stmt)
                artifacts = result.scalars().all()

                return [self._artifact_to_data(a) for a in artifacts]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get artifacts for type {artifact_type} conversation {conversation_id}: {e}")
            raise

    def _artifact_list_filters(
        self,
        *,
        user_id: str,
        artifact_type: str | None,
        state: str | None,
        exclude_artifact_types: Sequence[str],
    ) -> list[Any]:
        filters: list[Any] = [
            Conversation.is_active,
            ArtifactInstance.conversation_id == Conversation.id,
            self._conversation_grant_exists(user_id=user_id, required_access_level="viewer"),
        ]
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
        offset: int = 0,
    ) -> list[ArtifactData]:
        """List artifacts in conversations visible to a user."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(ArtifactInstance)
                    .join(Conversation, ArtifactInstance.conversation_id == Conversation.id)
                    .where(
                        *self._artifact_list_filters(
                            user_id=user_id,
                            artifact_type=artifact_type,
                            state=state,
                            exclude_artifact_types=exclude_artifact_types,
                        )
                    )
                    .order_by(desc(ArtifactInstance.created_at), ArtifactInstance.id)
                    .limit(limit)
                    .offset(offset)
                )
                result = await session.execute(stmt)
                return [self._artifact_to_data(artifact) for artifact in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list artifacts for user {user_id}: {e}")
            raise

    async def count_artifacts_for_user(
        self,
        user_id: str,
        *,
        artifact_type: str | None = None,
        state: str | None = None,
        exclude_artifact_types: Sequence[str] = (),
    ) -> int:
        """Count artifacts matching ``list_artifacts_for_user`` filters."""
        try:
            async with self.async_session_factory() as session:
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
                        )
                    )
                )
                return int((await session.scalar(stmt)) or 0)
        except SQLAlchemyError as e:
            logger.error(f"Failed to count artifacts for user {user_id}: {e}")
            raise

    async def delete_artifact(self, artifact_id: str) -> bool:
        """Delete an artifact instance by ID."""
        try:
            async with self.async_session_factory() as session, session.begin():
                artifact = await session.get(ArtifactInstance, artifact_id)
                if artifact is None:
                    return False
                await session.delete(artifact)
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete artifact {artifact_id}: {e}")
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

    async def update_artifact_state_if_matches(
        self,
        artifact_id: str,
        state: dict[str, Any],
        expected_state: dict[str, Any],
    ) -> tuple[ArtifactData | None, dict[str, Any], bool]:
        """Update artifact state under lock only if expected current state values still match."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
                )
                db_artifact = result.scalar_one_or_none()
                if not db_artifact:
                    return None, {}, False

                previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}
                matches = all(previous_state.get(key) == value for key, value in expected_state.items())
                if not matches:
                    return self._artifact_to_data(db_artifact), previous_state, False

                next_state = self._merge_artifact_state(
                    db_artifact.artifact_type,
                    previous_state,
                    state,
                )
                if next_state == previous_state:
                    return self._artifact_to_data(db_artifact), previous_state, True

                db_artifact.state = next_state
                db_artifact.updated_at = utc_now_aware()
                await self._touch_conversation_for_artifact(session, db_artifact.conversation_id)

                await session.commit()
                return self._artifact_to_data(db_artifact), previous_state, True

        except SQLAlchemyError as e:
            logger.error(f"Failed to conditionally update artifact state {artifact_id}: {e}")
            raise

    async def _update_artifact_state_locked(
        self,
        artifact_id: str,
        state: dict[str, Any],
    ) -> tuple[ArtifactData | None, dict[str, Any]]:
        async with self.async_session_factory() as session:
            result = await session.execute(
                select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
            )
            db_artifact = result.scalar_one_or_none()
            if not db_artifact:
                return None, {}

            previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}

            # Lock and merge in one transaction so concurrent PATCHes serialize.
            next_state = self._merge_artifact_state(
                db_artifact.artifact_type,
                previous_state,
                state,
            )
            if next_state == previous_state:
                return self._artifact_to_data(db_artifact), previous_state

            db_artifact.state = next_state
            db_artifact.updated_at = utc_now_aware()  # ArtifactInstance.updated_at is TIMESTAMPTZ
            await self._touch_conversation_for_artifact(session, db_artifact.conversation_id)

            await session.commit()
            return self._artifact_to_data(db_artifact), previous_state

    async def update_artifact_state_and_system_events(
        self,
        artifact_id: str,
        state: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
        *,
        system_event_builder: Callable[
            [ArtifactData, dict[str, Any]],
            Awaitable[Sequence[dict[str, Any]]] | Sequence[dict[str, Any]],
        ]
        | None = None,
    ) -> tuple[ArtifactData | None, dict[str, Any]]:
        """Update artifact state and upsert deterministic system-event parts atomically."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
                )
                db_artifact = result.scalar_one_or_none()
                if not db_artifact:
                    return None, {}

                previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}
                next_state = self._merge_artifact_state(
                    db_artifact.artifact_type,
                    previous_state,
                    state,
                )
                state_changed = next_state != previous_state
                if state_changed:
                    db_artifact.state = next_state
                    db_artifact.updated_at = utc_now_aware()
                updated_artifact = self._artifact_to_data(db_artifact)
                resolved_system_events = await self._build_system_events(
                    system_event_builder,
                    updated_artifact,
                    previous_state,
                )
                resolved_system_events = [*resolved_system_events, *system_events]

                if state_changed:
                    await self._upsert_system_events_or_touch(
                        session,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                elif resolved_system_events:
                    await self._upsert_system_event_parts(
                        session,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )

                await session.commit()
                return updated_artifact, previous_state

        except SQLAlchemyError as e:
            logger.error(f"Failed to update artifact state and system events {artifact_id}: {e}")
            raise

    async def update_artifact_state_and_system_events_if_matches(
        self,
        artifact_id: str,
        state: dict[str, Any],
        expected_state: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
        *,
        system_event_builder: Callable[
            [ArtifactData, dict[str, Any]],
            Awaitable[Sequence[dict[str, Any]]] | Sequence[dict[str, Any]],
        ]
        | None = None,
    ) -> tuple[ArtifactData | None, dict[str, Any], bool]:
        """Update artifact state and upsert deterministic system-event parts atomically if state matches."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
                )
                db_artifact = result.scalar_one_or_none()
                if not db_artifact:
                    return None, {}, False

                previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}
                matches = all(previous_state.get(key) == value for key, value in expected_state.items())
                if not matches:
                    return self._artifact_to_data(db_artifact), previous_state, False

                next_state = self._merge_artifact_state(
                    db_artifact.artifact_type,
                    previous_state,
                    state,
                )
                state_changed = next_state != previous_state
                if state_changed:
                    db_artifact.state = next_state
                    db_artifact.updated_at = utc_now_aware()
                updated_artifact = self._artifact_to_data(db_artifact)
                resolved_system_events = await self._build_system_events(
                    system_event_builder,
                    updated_artifact,
                    previous_state,
                )
                resolved_system_events = [*resolved_system_events, *system_events]

                if state_changed:
                    await self._upsert_system_events_or_touch(
                        session,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                elif resolved_system_events:
                    await self._upsert_system_event_parts(
                        session,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )

                await session.commit()
                return updated_artifact, previous_state, True

        except SQLAlchemyError as e:
            logger.error(f"Failed to conditionally update artifact state and system events {artifact_id}: {e}")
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
        content: dict[str, Any],
        updated_by_part_id: str,
        expected_version: int | None = None,
        merge_content: bool = False,
        merge_content_base: dict[str, Any] | None = None,
        touch_conversation: bool = True,
    ) -> ArtifactData | None:
        """Update an artifact's content (agent updating an existing artifact)."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
                )
                db_artifact = result.scalar_one_or_none()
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
                if content == current_content:
                    return self._artifact_to_data(db_artifact)

                db_artifact.content = content
                db_artifact.updated_by_part_id = updated_by_part_id
                db_artifact.updated_at = utc_now_aware()  # ArtifactInstance.updated_at is TIMESTAMPTZ
                if touch_conversation:
                    await self._touch_conversation_for_artifact(session, db_artifact.conversation_id)

                await session.commit()
                return self._artifact_to_data(db_artifact)

        except SQLAlchemyError as e:
            logger.error(f"Failed to update artifact content {artifact_id}: {e}")
            raise

    async def update_artifact_content_with_system_events(
        self,
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
        system_events: Sequence[dict[str, Any]] = (),
        expected_version: int | None = None,
        preserve_content_keys: Sequence[str] = (),
        *,
        system_event_builder: Callable[
            [ArtifactData],
            Awaitable[Sequence[dict[str, Any]]] | Sequence[dict[str, Any]],
        ]
        | None = None,
    ) -> ArtifactData | None:
        """Update artifact content and upsert deterministic system-event parts atomically."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
                )
                db_artifact = result.scalar_one_or_none()
                if not db_artifact:
                    return None

                self._raise_if_artifact_version_mismatch(db_artifact, artifact_id, expected_version)

                current_content = db_artifact.content if isinstance(db_artifact.content, dict) else {}
                if preserve_content_keys:
                    preserved_content = {
                        key: current_content[key] for key in preserve_content_keys if key in current_content
                    }
                    content = {**content, **preserved_content}
                content_changed = content != current_content
                if content_changed:
                    db_artifact.content = content
                    db_artifact.updated_by_part_id = updated_by_part_id
                    db_artifact.updated_at = utc_now_aware()
                updated_artifact = self._artifact_to_data(db_artifact)
                resolved_system_events = await self._build_system_events(system_event_builder, updated_artifact)
                resolved_system_events = [*resolved_system_events, *system_events]

                if content_changed:
                    await self._upsert_system_events_or_touch(
                        session,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                elif resolved_system_events:
                    await self._upsert_system_event_parts(
                        session,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )

                await session.commit()
                return updated_artifact

        except SQLAlchemyError as e:
            logger.error(f"Failed to update artifact content and system events {artifact_id}: {e}")
            raise

    async def update_artifact_content_state_with_system_events(
        self,
        artifact_id: str,
        content: dict[str, Any],
        state: dict[str, Any],
        updated_by_part_id: str,
        system_events: Sequence[dict[str, Any]] = (),
        expected_version: int | None = None,
        *,
        system_event_builder: Callable[
            [ArtifactData],
            Awaitable[Sequence[dict[str, Any]]] | Sequence[dict[str, Any]],
        ]
        | None = None,
    ) -> ArtifactData | None:
        """Update artifact content/state and upsert deterministic system-event parts atomically."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
                )
                db_artifact = result.scalar_one_or_none()
                if not db_artifact:
                    return None

                self._raise_if_artifact_version_mismatch(db_artifact, artifact_id, expected_version)

                previous_state = dict(db_artifact.state) if isinstance(db_artifact.state, dict) else {}
                current_content = db_artifact.content if isinstance(db_artifact.content, dict) else {}
                next_state = self._merge_artifact_state(db_artifact.artifact_type, previous_state, state)
                content_changed = content != current_content
                state_changed = next_state != previous_state
                if content_changed:
                    db_artifact.content = content
                    db_artifact.updated_by_part_id = updated_by_part_id
                if state_changed:
                    db_artifact.state = next_state
                if content_changed or state_changed:
                    db_artifact.updated_at = utc_now_aware()
                updated_artifact = self._artifact_to_data(db_artifact)
                resolved_system_events = await self._build_system_events(system_event_builder, updated_artifact)
                resolved_system_events = [*resolved_system_events, *system_events]

                if content_changed or state_changed:
                    await self._upsert_system_events_or_touch(
                        session,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )
                elif resolved_system_events:
                    await self._upsert_system_event_parts(
                        session,
                        conversation_id=updated_artifact.conversation_id,
                        system_events=resolved_system_events,
                    )

                await session.commit()
                return updated_artifact

        except SQLAlchemyError as e:
            logger.error(f"Failed to update artifact content/state and system events {artifact_id}: {e}")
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

            now = utc_now_naive()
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
                await self._touch_conversation_for_artifact(session, conversation_id)
                continue

            reserved_seq_result = await session.execute(
                text(
                    """
                    UPDATE conversations
                    SET next_conversation_part_seq = next_conversation_part_seq + 1
                    WHERE id = :conversation_id
                    RETURNING next_conversation_part_seq - 1 AS seq
                    """
                ),
                {"conversation_id": conversation_id},
            )
            reserved_seq_row = reserved_seq_result.first()
            if reserved_seq_row is None:
                raise ValueError(f"Conversation not found: {conversation_id}")

            upsert_stmt = (
                pg_insert(ConversationPart)
                .values(
                    id=part_id,
                    conversation_id=conversation_id,
                    part_type=SYSTEM_EVENT_PART_TYPE,
                    seq=int(reserved_seq_row.seq),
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

            await session.execute(
                text(
                    "UPDATE conversations "
                    "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now), "
                    "    replay_version = replay_version + 1 "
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
        agent_name = _validate_agent_name(name)

        stmt = select(Agent.id).where(func.lower(Agent.name) == agent_name.lower())
        if exclude_agent_id:
            stmt = stmt.where(Agent.id != exclude_agent_id)
        stmt = stmt.limit(1)

        existing_agent_id = (await session.execute(stmt)).scalar_one_or_none()
        if existing_agent_id:
            raise ValueError(f"Agent name '{agent_name}' is already in use")

    # Agent operations
    async def create_agent(self, agent: AgentConfig) -> AgentConfig:
        """Create a new agent."""
        try:
            async with self.async_session_factory() as session:
                agent_name = _validate_agent_name(agent.name)
                await self._assert_agent_name_available(session, name=agent_name)
                db_agent = Agent(
                    id=agent.id,
                    name=agent_name,
                    description=agent.description,
                    icon=agent.icon,
                    icon_type=agent.icon_type or "heroicon",
                    created_by_user_id=getattr(agent, "created_by_user_id", None),  # Auth0 user ID string
                    is_system_agent=agent.is_system_agent,
                    tool_count=agent.tool_count,
                    sub_agent_count=agent.sub_agent_count,
                    llm_config=agent.llm_config,
                    system_prompt=agent.system_prompt,
                    custom_instructions=agent.custom_instructions,
                    additional_context=agent.additional_context,
                    max_turns=agent.max_turns,
                    voice=agent.voice,
                    style=agent.style,
                    verbosity=agent.verbosity,
                    enable_planning=agent.enable_planning,
                    enable_reflection=agent.enable_reflection,
                    max_reflection_attempts=agent.max_reflection_attempts,
                    max_conversation_messages=agent.max_conversation_messages,
                    keep_messages=agent.keep_messages,
                    extra_metadata={
                        **(agent.metadata or {}),
                        **({"label": agent.label} if agent.label is not None else {}),
                        **({"icon_color": agent.icon_color} if agent.icon_color is not None else {}),
                    },
                    created_at=agent.created_at,
                    updated_at=agent.updated_at,
                    is_active=agent.is_active,
                )
                session.add(db_agent)
                await session.commit()
                return self._agent_to_data(db_agent)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create agent {agent.id}: {e}")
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
                agent_name = _validate_agent_name(name)
                stmt = select(Agent).where(
                    func.lower(Agent.name) == agent_name.lower(),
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

                if "name" in updates:
                    agent_name = _validate_agent_name(updates["name"])
                    updates["name"] = agent_name
                    if agent_name.lower() != (db_agent.name or "").lower():
                        await self._assert_agent_name_available(
                            session,
                            name=agent_name,
                            exclude_agent_id=agent_id,
                        )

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
        return await self._delete_by_id(Agent, agent_id, "agent")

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
                    agent_name = _validate_agent_name(agent_data["name"])
                    stmt = select(Agent).where(func.lower(Agent.name) == agent_name.lower())
                    result = await session.execute(stmt)
                    db_agent = result.scalar_one_or_none()

                now = utc_now_naive()

                if db_agent:
                    requested_name = agent_data.get("name")
                    if requested_name is not None:
                        agent_name = _validate_agent_name(requested_name)
                        agent_data["name"] = agent_name
                        if agent_name.lower() != (db_agent.name or "").lower():
                            await self._assert_agent_name_available(
                                session,
                                name=agent_name,
                                exclude_agent_id=str(db_agent.id),
                            )

                    # Update existing agent
                    self._apply_updates(
                        db_agent,
                        agent_data,
                        skip_keys={"agent_id", "created_at"},
                        skip_none=True,
                    )
                    db_agent.updated_at = now
                    logger.debug(f"Updated agent '{db_agent.name}' (ID: {db_agent.id})")
                else:
                    # Create new agent

                    agent_id = agent_data.get("agent_id") or str(uuid.uuid4())
                    agent_name = _validate_agent_name(agent_data.get("name"))
                    await self._assert_agent_name_available(session, name=agent_name)

                    db_agent = Agent(
                        id=agent_id,
                        name=agent_name,
                        description=agent_data.get("description"),
                        icon=agent_data.get("icon"),
                        icon_type=agent_data.get("icon_type", "heroicon"),
                        created_by_user_id=agent_data.get("created_by_user_id"),  # Auth0 user ID string
                        is_system_agent=agent_data.get("is_system_agent", True),
                        tool_count=agent_data.get("tool_count", 0),
                        sub_agent_count=agent_data.get("sub_agent_count", 0),
                        llm_config=agent_data.get("llm_config"),
                        system_prompt=agent_data.get("system_prompt"),
                        custom_instructions=agent_data.get("custom_instructions"),
                        additional_context=agent_data.get("additional_context"),
                        max_turns=agent_data.get("max_turns", 10),
                        voice=agent_data.get("voice", "default"),
                        style=agent_data.get("style", "default"),
                        verbosity=agent_data.get("verbosity", "medium"),
                        enable_planning=agent_data.get("enable_planning", False),
                        enable_reflection=agent_data.get("enable_reflection", False),
                        max_reflection_attempts=agent_data.get("max_reflection_attempts", 3),
                        max_conversation_messages=agent_data.get("max_conversation_messages", 50),
                        keep_messages=agent_data.get("keep_messages", 5),
                        extra_metadata=agent_data.get("metadata"),
                        created_at=now,
                        updated_at=now,
                        is_active=agent_data.get("is_active", True),
                    )
                    session.add(db_agent)
                    logger.debug(f"Created agent '{db_agent.name}' (ID: {db_agent.id})")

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

    async def count_agents(self) -> int:
        """Return the total number of agents."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(select(func.count(Agent.id)))
                return result.scalar_one()
        except SQLAlchemyError as e:
            logger.error(f"Failed to count agents: {e}")
            raise

    # ==========================================================================
    # Agent-Tool assignment operations (agent_tools table)
    # ==========================================================================

    async def assign_tool_to_agent(self, agent_id: str, tool_name: str, config: dict[str, Any] | None = None) -> bool:
        """Assign a tool to an agent in the agent_tools junction table.

        Acquires the same transaction-scoped advisory lock that
        ``ToolService.delete_tool`` uses. Without it, a concurrent
        unregister could pass its `count_active_assignments == 0` check
        between this insert and its cascade `UPDATE agent_tools`,
        silently wiping the row this insert just created.
        """

        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                    {"lock_key": f"tool:{tool_name}"},
                )
                # Insert empty config for new links, but preserve existing per-agent overrides
                # when callers are only re-asserting that a tool should be assigned.
                config_json = json.dumps(config if config is not None else {})
                preserve_existing_config = config is None
                await session.execute(
                    text("""
                        INSERT INTO agent_tools (agent_id, tool_name, config, is_active)
                        VALUES (:agent_id, :tool_name, CAST(:config AS jsonb), true)
                        ON CONFLICT (agent_id, tool_name) DO UPDATE SET
                            config = CASE
                                WHEN :preserve_existing_config THEN agent_tools.config
                                ELSE CAST(:config AS jsonb)
                            END,
                            is_active = true,
                            updated_at = CURRENT_TIMESTAMP
                    """),
                    {
                        "agent_id": agent_id,
                        "tool_name": tool_name,
                        "config": config_json,
                        "preserve_existing_config": preserve_existing_config,
                    },
                )
                await session.commit()
                logger.debug(f"Assigned tool '{tool_name}' to agent {agent_id}")
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to assign tool '{tool_name}' to agent {agent_id}: {e}")
            raise

    async def unassign_tool_from_agent(self, agent_id: str, tool_name: str) -> bool:
        """Deactivate a tool assignment, creating an explicit inactive row when needed."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text("""
                        INSERT INTO agent_tools (agent_id, tool_name, config, is_active)
                        VALUES (:agent_id, :tool_name, '{}'::jsonb, false)
                        ON CONFLICT (agent_id, tool_name) DO UPDATE SET
                            is_active = false,
                            updated_at = CURRENT_TIMESTAMP
                    """),
                    {"agent_id": agent_id, "tool_name": tool_name},
                )
                await session.commit()
                logger.debug(f"Unassigned tool '{tool_name}' from agent {agent_id}")
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to unassign tool '{tool_name}' from agent {agent_id}: {e}")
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
                        WHERE agent_id = :agent_id AND tool_name = :tool_name
                    """),
                    {"agent_id": agent_id, "tool_name": tool_name, "patch": patch_json},
                )
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to update config for tool '{tool_name}' on agent {agent_id}: {e}")
            raise

    # --- Agent-resource junctions (knowledge_bases, skills, artifacts) ---
    # Same shape for all three: assign/unassign/get. Membership is the
    # whole contract — no per-assignment config is stored.

    async def assign_knowledge_base(self, agent_id: str, knowledge_base_id: str) -> bool:
        return await self._assign_resource("agent_knowledge_bases", "knowledge_base_id", agent_id, knowledge_base_id)

    async def unassign_knowledge_base(self, agent_id: str, knowledge_base_id: str) -> bool:
        return await self._unassign_resource("agent_knowledge_bases", "knowledge_base_id", agent_id, knowledge_base_id)

    async def get_knowledge_bases(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_knowledge_bases", "knowledge_base_id", agent_id)

    async def assign_skill(self, agent_id: str, skill_id: str) -> bool:
        return await self._assign_resource("agent_skills", "skill_id", agent_id, skill_id)

    async def assign_skill_if_absent(self, agent_id: str, skill_id: str) -> bool:
        return await self._assign_resource_if_absent("agent_skills", "skill_id", agent_id, skill_id)

    async def unassign_skill(self, agent_id: str, skill_id: str) -> bool:
        return await self._unassign_resource("agent_skills", "skill_id", agent_id, skill_id)

    async def get_skills(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_skills", "skill_id", agent_id)

    async def assign_artifact(self, agent_id: str, artifact_id: str) -> bool:
        return await self._assign_resource("agent_artifacts", "artifact_id", agent_id, artifact_id)

    async def assign_artifact_if_absent(self, agent_id: str, artifact_id: str) -> bool:
        return await self._assign_resource_if_absent("agent_artifacts", "artifact_id", agent_id, artifact_id)

    async def unassign_artifact(self, agent_id: str, artifact_id: str) -> bool:
        return await self._unassign_resource("agent_artifacts", "artifact_id", agent_id, artifact_id)

    async def get_artifacts(self, agent_id: str) -> list[str]:
        return await self._get_resource_ids("agent_artifacts", "artifact_id", agent_id)

    async def _assign_resource(
        self,
        table: str,
        resource_col: str,
        agent_id: str,
        resource_id: str,
    ) -> bool:
        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text(
                        f"INSERT INTO {table} (agent_id, {resource_col}, is_active) "
                        f"VALUES (:agent_id, CAST(:resource_id AS uuid), true) "
                        f"ON CONFLICT (agent_id, {resource_col}) DO UPDATE SET "
                        f"is_active = true, updated_at = CURRENT_TIMESTAMP"
                    ),
                    {"agent_id": agent_id, "resource_id": resource_id},
                )
                await session.commit()
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to assign {resource_col}={resource_id!r} to agent {agent_id}: {e}")
            raise

    async def _assign_resource_if_absent(
        self,
        table: str,
        resource_col: str,
        agent_id: str,
        resource_id: str,
    ) -> bool:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        f"INSERT INTO {table} (agent_id, {resource_col}, is_active) "
                        f"VALUES (:agent_id, CAST(:resource_id AS uuid), true) "
                        f"ON CONFLICT (agent_id, {resource_col}) DO NOTHING"
                    ),
                    {"agent_id": agent_id, "resource_id": resource_id},
                )
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to assign missing {resource_col}={resource_id!r} to agent {agent_id}: {e}")
            raise

    async def _unassign_resource(self, table: str, resource_col: str, agent_id: str, resource_id: str) -> bool:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        f"UPDATE {table} SET is_active = false, updated_at = CURRENT_TIMESTAMP "
                        f"WHERE agent_id = :agent_id AND {resource_col} = CAST(:resource_id AS uuid)"
                    ),
                    {"agent_id": agent_id, "resource_id": resource_id},
                )
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to unassign {resource_col}={resource_id!r} from agent {agent_id}: {e}")
            raise

    async def _get_resource_ids(self, table: str, resource_col: str, agent_id: str) -> list[str]:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(f"SELECT {resource_col}::text FROM {table} WHERE agent_id = :agent_id AND is_active = true"),
                    {"agent_id": agent_id},
                )
                return [row[0] for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get {resource_col}s for agent {agent_id}: {e}")
            raise

    # Inverse of ``_get_resource_ids``: starts from a resource id list and
    # returns the agent names bound to each. Powers the ``agents`` chip column
    # on the SPA's KB / Skills / Artifact-Types settings tables.

    async def get_agent_names_by_kb(self, kb_ids: list[str]) -> dict[str, list[str]]:
        return await self._get_agent_names_by_resource("agent_knowledge_bases", "knowledge_base_id", kb_ids)

    async def get_agent_names_by_skill(self, skill_ids: list[str]) -> dict[str, list[str]]:
        return await self._get_agent_names_by_resource("agent_skills", "skill_id", skill_ids)

    async def get_agent_names_by_artifact(self, artifact_ids: list[str]) -> dict[str, list[str]]:
        return await self._get_agent_names_by_resource("agent_artifacts", "artifact_id", artifact_ids)

    async def _get_agent_names_by_resource(
        self,
        table: str,
        resource_col: str,
        resource_ids: list[str],
    ) -> dict[str, list[str]]:
        """``{resource_id: [agent_name, ...]}`` for the given junction table.

        Joins ``<table>`` to ``agents`` and returns active bindings only,
        sorted by agent name within each resource. Every input id is keyed
        in the result (empty list when no active bindings) so callers can
        index without ``.get`` defaults.
        """
        mapping: dict[str, list[str]] = {rid: [] for rid in resource_ids}
        if not resource_ids:
            return mapping
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        f"SELECT j.{resource_col}::text, a.name "
                        f"FROM {table} j JOIN agents a ON a.id = j.agent_id "
                        f"WHERE j.is_active = true AND a.is_active = true "
                        f"AND j.{resource_col} = ANY(:ids) "
                        f"ORDER BY j.{resource_col}, a.name"
                    ),
                    {"ids": [uuid.UUID(rid) for rid in resource_ids]},
                )
                for resource_id, agent_name in result.all():
                    mapping[resource_id].append(agent_name)
            return mapping
        except SQLAlchemyError as e:
            logger.error(f"Failed to get agent names for {resource_col}s {resource_ids!r}: {e}")
            raise

    async def _delete_by_id(self, model: type, row_id: str, label: str) -> bool:
        """Delete a row by primary key. Returns True if a row was deleted."""
        try:
            async with self.async_session_factory() as session:
                row = await session.get(model, row_id)
                if not row:
                    return False
                await session.delete(row)
                await session.commit()
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete {label} {row_id}: {e}")
            raise

    async def _upsert_catalog_row(
        self,
        session: AsyncSession,
        *,
        table: str,
        row_id: str,
        fields: dict[str, Any],
        jsonb_fields: frozenset[str] = frozenset(),
        update_fields: frozenset[str] | None = None,
    ) -> None:
        update_columns = update_fields if update_fields is not None else frozenset(fields)
        columns = ["id", *fields.keys()]
        values = [
            "CAST(:id AS uuid)",
            *[f"CAST(:{column} AS jsonb)" if column in jsonb_fields else f":{column}" for column in fields],
        ]
        updates = [f"{column} = EXCLUDED.{column}" for column in fields if column in update_columns]
        updates.append("updated_at = CURRENT_TIMESTAMP")
        await session.execute(
            text(
                f"INSERT INTO {table} ({', '.join(columns)}) "
                f"VALUES ({', '.join(values)}) "
                f"ON CONFLICT (id) DO UPDATE SET {', '.join(updates)}"
            ),
            {"id": row_id, **fields},
        )

    # ==========================================================================
    # Skill catalog CRUD (skills + skill_files tables).
    # ==========================================================================

    async def upsert_db_skill(
        self,
        *,
        id: str,
        name: str,
        description: str,
        body: str,
        tags: list[str] | None = None,
        files: dict[str, str] | None = None,
        created_by_user_id: str | None = None,
        is_system_skill: bool = False,
    ) -> dict[str, Any]:
        """Idempotent upsert of a skill row + its support files.

        Used by both bootstrap (framework defaults) and tenant CRUD.
        """
        try:
            async with self.async_session_factory() as session:
                await self._upsert_catalog_row(
                    session,
                    table="skills",
                    row_id=id,
                    fields={
                        "name": name,
                        "description": description,
                        "body": body,
                        "tags": json.dumps(list(tags or [])),
                        "created_by_user_id": created_by_user_id,
                        "is_system_skill": is_system_skill,
                        "enabled": True,
                        "is_active": True,
                    },
                    jsonb_fields=frozenset({"tags"}),
                    update_fields=frozenset({"name", "description", "body", "tags", "is_system_skill", "is_active"}),
                )

                if files is not None:
                    await session.execute(
                        text("DELETE FROM skill_files WHERE skill_id = CAST(:id AS uuid)"),
                        {"id": id},
                    )
                    for path, content in files.items():
                        await session.execute(
                            text(
                                "INSERT INTO skill_files (skill_id, path, content) "
                                "VALUES (CAST(:id AS uuid), :path, :content)"
                            ),
                            {"id": id, "path": path, "content": content},
                        )

                await session.commit()
            return await self.get_db_skill(id=id, include_disabled=True) or {}
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert skill {id!r}: {e}")
            raise

    async def get_db_skill(
        self,
        *,
        id: str | None = None,
        name: str | None = None,
        include_disabled: bool = False,
    ) -> dict[str, Any] | None:
        if not (id or name):
            raise ValueError("get_db_skill requires id= or name=")
        try:
            async with self.async_session_factory() as session:
                enabled_filter = "" if include_disabled else " AND enabled = true"
                if id:
                    result = await session.execute(
                        text(
                            "SELECT id::text, name, description, body, tags, enabled, "
                            "created_by_user_id, is_system_skill, created_at, updated_at, revision "
                            "FROM skills WHERE id = CAST(:id AS uuid) AND is_active = true" + enabled_filter
                        ),
                        {"id": id},
                    )
                else:
                    result = await session.execute(
                        text(
                            "SELECT id::text, name, description, body, tags, enabled, "
                            "created_by_user_id, is_system_skill, created_at, updated_at, revision "
                            "FROM skills WHERE name = :name AND is_active = true" + enabled_filter
                        ),
                        {"name": name},
                    )
                row = result.fetchone()
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get skill ({id=}, {name=}): {e}")
            raise

    async def list_db_skills(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        try:
            async with self.async_session_factory() as session:
                enabled_filter = "" if include_disabled else " AND enabled = true"
                result = await session.execute(
                    text(
                        "SELECT id::text, name, description, body, tags, enabled, "
                        "created_by_user_id, is_system_skill, created_at, updated_at, revision "
                        "FROM skills WHERE is_active = true" + enabled_filter + " ORDER BY name"
                    )
                )
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list skills: {e}")
            raise

    async def create_db_skill(
        self,
        *,
        name: str,
        description: str,
        body: str,
        tags: list[str] | None = None,
        files: dict[str, str] | None = None,
        created_by_user_id: str | None,
    ) -> dict[str, Any]:
        return await self.upsert_db_skill(
            id=str(uuid.uuid4()),
            name=name,
            description=description,
            body=body,
            tags=tags,
            files=files,
            created_by_user_id=created_by_user_id,
            is_system_skill=False,
        )

    async def update_db_skill(
        self,
        skill_id: str,
        *,
        description: str | None = None,
        body: str | None = None,
        tags: list[str] | None = None,
        upsert_files: dict[str, str] | None = None,
        delete_file_paths: list[str] | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        params: dict[str, Any] = {"id": skill_id}
        where_parts = ["id = CAST(:id AS uuid)", "is_active = true"]
        if expected_revision is not None:
            where_parts.append("revision = :expected_revision")
            params["expected_revision"] = expected_revision
        if description is not None:
            sets.append("description = :description")
            params["description"] = description
        if body is not None:
            sets.append("body = :body")
            params["body"] = body
        if tags is not None:
            sets.append("tags = CAST(:tags AS jsonb)")
            params["tags"] = json.dumps(list(tags))

        if not sets and upsert_files is None and delete_file_paths is None:
            return await self.get_db_skill(id=skill_id, include_disabled=True)

        try:
            async with self.async_session_factory() as session:
                if expected_revision is not None:
                    lock = await session.execute(
                        text(
                            "SELECT revision FROM skills WHERE id = CAST(:id AS uuid) AND is_active = true FOR UPDATE"
                        ),
                        {"id": skill_id},
                    )
                    current = lock.first()
                    if current is None or int(current.revision) != expected_revision:
                        await session.rollback()
                        return None
                if sets:
                    sets.append("updated_at = CURRENT_TIMESTAMP")
                    sets.append("revision = revision + 1")
                    await session.execute(
                        text(f"UPDATE skills SET {', '.join(sets)} WHERE {' AND '.join(where_parts)}"),
                        params,
                    )
                files_changed = False
                if upsert_files is not None:
                    for path, content in upsert_files.items():
                        await session.execute(
                            text(
                                "INSERT INTO skill_files (skill_id, path, content) "
                                "VALUES (CAST(:id AS uuid), :path, :content) "
                                "ON CONFLICT (skill_id, path) DO UPDATE SET "
                                "content = EXCLUDED.content, updated_at = CURRENT_TIMESTAMP"
                            ),
                            {"id": skill_id, "path": path, "content": content},
                        )
                    files_changed = True
                if delete_file_paths is not None:
                    for path in delete_file_paths:
                        await session.execute(
                            text("DELETE FROM skill_files WHERE skill_id = CAST(:id AS uuid) AND path = :path"),
                            {"id": skill_id, "path": path},
                        )
                    files_changed = True
                if files_changed and not sets:
                    await session.execute(
                        text(
                            "UPDATE skills SET updated_at = CURRENT_TIMESTAMP, revision = revision + 1 "
                            f"WHERE {' AND '.join(where_parts)}"
                        ),
                        params,
                    )
                await session.commit()
        except SQLAlchemyError as e:
            logger.error(f"Failed to update skill {skill_id!r}: {e}")
            raise
        return await self.get_db_skill(id=skill_id, include_disabled=True)

    async def delete_db_skill(self, skill_id: str) -> bool:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        "UPDATE skills SET is_active = false, updated_at = CURRENT_TIMESTAMP "
                        "WHERE id = CAST(:id AS uuid)"
                    ),
                    {"id": skill_id},
                )
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete skill {skill_id!r}: {e}")
            raise

    async def set_db_skill_available(self, skill_id: str, available: bool) -> dict[str, Any] | None:
        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text(
                        "UPDATE skills SET enabled = :enabled, updated_at = CURRENT_TIMESTAMP, revision = revision + 1 "
                        "WHERE id = CAST(:id AS uuid) AND is_active = true"
                    ),
                    {"id": skill_id, "enabled": available},
                )
                await session.commit()
            return await self.get_db_skill(id=skill_id, include_disabled=True)
        except SQLAlchemyError as e:
            logger.error(f"Failed to set skill {skill_id!r} available={available}: {e}")
            raise

    # ==========================================================================
    # Artifact catalog CRUD (artifacts table — distinct from artifact_instances).
    # ==========================================================================

    async def upsert_db_artifact(
        self,
        *,
        id: str,
        name: str,
        description: str,
        body: str,
        label: str,
        icon: str,
        default_status: str = "Draft",
        in_progress_status: str = "",
        actions: dict[str, str | None] | None = None,
        requires_review: bool = False,
        review_resolves_on: Sequence[str] | None = None,
        supports_streaming: bool = True,
        display_mode: str = "panel",
        summarizer_name: str | None = None,
        created_by_user_id: str | None = None,
    ) -> dict[str, Any]:
        """Idempotent upsert of an artifact catalog row."""
        try:
            async with self.async_session_factory() as session:
                await self._upsert_catalog_row(
                    session,
                    table="artifacts",
                    row_id=id,
                    fields={
                        "name": name,
                        "description": description,
                        "body": body,
                        "label": label,
                        "icon": icon,
                        "default_status": default_status,
                        "in_progress_status": in_progress_status,
                        "actions": json.dumps(actions or {}),
                        "requires_review": requires_review,
                        "review_resolves_on": json.dumps(list(review_resolves_on or ())),
                        "supports_streaming": supports_streaming,
                        "display_mode": display_mode,
                        "summarizer_name": summarizer_name,
                        "created_by_user_id": created_by_user_id,
                        "enabled": True,
                        "is_active": True,
                    },
                    jsonb_fields=frozenset({"actions", "review_resolves_on"}),
                    update_fields=frozenset(
                        {
                            "name",
                            "description",
                            "body",
                            "label",
                            "icon",
                            "default_status",
                            "in_progress_status",
                            "actions",
                            "requires_review",
                            "review_resolves_on",
                            "supports_streaming",
                            "display_mode",
                            "summarizer_name",
                            "is_active",
                        }
                    ),
                )
                await session.commit()
            return await self.get_db_artifact(id=id, include_disabled=True) or {}
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert artifact {id!r}: {e}")
            raise

    async def get_db_artifact(
        self,
        *,
        id: str | None = None,
        name: str | None = None,
        include_disabled: bool = False,
    ) -> dict[str, Any] | None:
        if not (id or name):
            raise ValueError("get_db_artifact requires id= or name=")
        try:
            async with self.async_session_factory() as session:
                enabled_filter = "" if include_disabled else " AND enabled = true"
                cols = (
                    "id::text, name, description, body, label, icon, default_status, "
                    "in_progress_status, actions, requires_review, review_resolves_on, "
                    "supports_streaming, display_mode, summarizer_name, enabled, "
                    "created_by_user_id, created_at, updated_at"
                )
                if id:
                    result = await session.execute(
                        text(
                            f"SELECT {cols} FROM artifacts "
                            "WHERE id = CAST(:id AS uuid) AND is_active = true" + enabled_filter
                        ),
                        {"id": id},
                    )
                else:
                    result = await session.execute(
                        text(f"SELECT {cols} FROM artifacts WHERE name = :name AND is_active = true" + enabled_filter),
                        {"name": name},
                    )
                row = result.fetchone()
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get artifact ({id=}, {name=}): {e}")
            raise

    async def list_db_artifacts(self, *, include_disabled: bool = False) -> list[dict[str, Any]]:
        try:
            async with self.async_session_factory() as session:
                enabled_filter = "" if include_disabled else " AND enabled = true"
                cols = (
                    "id::text, name, description, body, label, icon, default_status, "
                    "in_progress_status, actions, requires_review, review_resolves_on, "
                    "supports_streaming, display_mode, summarizer_name, enabled, "
                    "created_by_user_id, created_at, updated_at"
                )
                result = await session.execute(
                    text(f"SELECT {cols} FROM artifacts WHERE is_active = true" + enabled_filter + " ORDER BY name")
                )
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list artifacts: {e}")
            raise

    async def create_db_artifact(
        self,
        *,
        name: str,
        description: str,
        body: str,
        label: str,
        icon: str = "sparkles",
        default_status: str = "Draft",
        in_progress_status: str = "",
        actions: dict[str, str | None] | None = None,
        requires_review: bool = False,
        review_resolves_on: Sequence[str] | None = None,
        supports_streaming: bool = True,
        display_mode: str = "panel",
        summarizer_name: str | None = None,
        created_by_user_id: str | None,
    ) -> dict[str, Any]:
        return await self.upsert_db_artifact(
            id=str(uuid.uuid4()),
            name=name,
            description=description,
            body=body,
            label=label,
            icon=icon,
            default_status=default_status,
            in_progress_status=in_progress_status,
            actions=actions,
            requires_review=requires_review,
            review_resolves_on=review_resolves_on,
            supports_streaming=supports_streaming,
            display_mode=display_mode,
            summarizer_name=summarizer_name,
            created_by_user_id=created_by_user_id,
        )

    async def create_db_artifact_assigned_to_agent(
        self,
        *,
        agent_id: str,
        name: str,
        description: str,
        body: str,
        label: str,
        icon: str = "sparkles",
        default_status: str = "Draft",
        in_progress_status: str = "",
        actions: dict[str, str | None] | None = None,
        requires_review: bool = False,
        review_resolves_on: Sequence[str] | None = None,
        supports_streaming: bool = True,
        display_mode: str = "panel",
        summarizer_name: str | None = None,
        created_by_user_id: str | None,
    ) -> dict[str, Any]:
        artifact_id = str(uuid.uuid4())
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        """
                        WITH inserted_artifact AS (
                            INSERT INTO artifacts (
                                id, name, description, body, label, icon,
                                default_status, in_progress_status, actions,
                                requires_review, review_resolves_on, supports_streaming,
                                display_mode, summarizer_name, created_by_user_id, enabled, is_active
                            )
                            VALUES (
                                CAST(:id AS uuid), :name, :description, :body, :label, :icon,
                                :default_status, :in_progress_status, CAST(:actions AS jsonb),
                                :requires_review, CAST(:review_resolves_on AS jsonb), :supports_streaming,
                                :display_mode, :summarizer_name, :created_by, true, true
                            )
                            RETURNING
                                id,
                                id::text AS text_id,
                                name,
                                description,
                                body,
                                label,
                                icon,
                                default_status,
                                in_progress_status,
                                actions,
                                requires_review,
                                review_resolves_on,
                                supports_streaming,
                                display_mode,
                                summarizer_name,
                                enabled,
                                created_by_user_id,
                                created_at,
                                updated_at
                        ),
                        assigned_artifact AS (
                            INSERT INTO agent_artifacts (agent_id, artifact_id, is_active)
                            SELECT CAST(:agent_id AS uuid), id, true
                            FROM inserted_artifact
                            ON CONFLICT (agent_id, artifact_id) DO UPDATE SET
                                is_active = true,
                                updated_at = CURRENT_TIMESTAMP
                            RETURNING artifact_id
                        )
                        SELECT
                            ia.text_id AS id,
                            ia.name,
                            ia.description,
                            ia.body,
                            ia.label,
                            ia.icon,
                            ia.default_status,
                            ia.in_progress_status,
                            ia.actions,
                            ia.requires_review,
                            ia.review_resolves_on,
                            ia.supports_streaming,
                            ia.display_mode,
                            ia.summarizer_name,
                            ia.enabled,
                            ia.created_by_user_id,
                            ia.created_at,
                            ia.updated_at
                        FROM inserted_artifact ia
                        JOIN assigned_artifact aa ON aa.artifact_id = ia.id
                        """
                    ),
                    {
                        "id": artifact_id,
                        "agent_id": agent_id,
                        "name": name,
                        "description": description,
                        "body": body,
                        "label": label,
                        "icon": icon,
                        "default_status": default_status,
                        "in_progress_status": in_progress_status,
                        "actions": json.dumps(actions or {}),
                        "requires_review": requires_review,
                        "review_resolves_on": json.dumps(list(review_resolves_on or ())),
                        "supports_streaming": supports_streaming,
                        "display_mode": display_mode,
                        "summarizer_name": summarizer_name,
                        "created_by": created_by_user_id,
                    },
                )
                row = result.fetchone()
                await session.commit()
                return dict(row._mapping) if row else {}
        except SQLAlchemyError as e:
            logger.error(f"Failed to create artifact {artifact_id!r} assigned to agent {agent_id!r}: {e}")
            raise

    async def update_db_artifact(
        self,
        artifact_id: str,
        *,
        description: str | None = None,
        body: str | None = None,
        label: str | None = None,
        icon: str | None = None,
        default_status: str | None = None,
        in_progress_status: str | None = None,
        actions: dict[str, str | None] | None = None,
        requires_review: bool | None = None,
        review_resolves_on: Sequence[str] | None = None,
        supports_streaming: bool | None = None,
        display_mode: str | None = None,
        summarizer_name: str | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        params: dict[str, Any] = {"id": artifact_id}
        if description is not None:
            sets.append("description = :description")
            params["description"] = description
        if body is not None:
            sets.append("body = :body")
            params["body"] = body
        if label is not None:
            sets.append("label = :label")
            params["label"] = label
        if icon is not None:
            sets.append("icon = :icon")
            params["icon"] = icon
        if default_status is not None:
            sets.append("default_status = :default_status")
            params["default_status"] = default_status
        if in_progress_status is not None:
            sets.append("in_progress_status = :in_progress_status")
            params["in_progress_status"] = in_progress_status
        if actions is not None:
            sets.append("actions = CAST(:actions AS jsonb)")
            params["actions"] = json.dumps(actions)
        if requires_review is not None:
            sets.append("requires_review = :requires_review")
            params["requires_review"] = requires_review
        if review_resolves_on is not None:
            sets.append("review_resolves_on = CAST(:review_resolves_on AS jsonb)")
            params["review_resolves_on"] = json.dumps(list(review_resolves_on))
        if supports_streaming is not None:
            sets.append("supports_streaming = :supports_streaming")
            params["supports_streaming"] = supports_streaming
        if display_mode is not None:
            sets.append("display_mode = :display_mode")
            params["display_mode"] = display_mode
        if summarizer_name is not None:
            sets.append("summarizer_name = :summarizer_name")
            params["summarizer_name"] = summarizer_name
        if not sets:
            return await self.get_db_artifact(id=artifact_id, include_disabled=True)
        sets.append("updated_at = CURRENT_TIMESTAMP")

        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text(f"UPDATE artifacts SET {', '.join(sets)} WHERE id = CAST(:id AS uuid) AND is_active = true"),
                    params,
                )
                await session.commit()
            return await self.get_db_artifact(id=artifact_id, include_disabled=True)
        except SQLAlchemyError as e:
            logger.error(f"Failed to update artifact {artifact_id!r}: {e}")
            raise

    async def delete_db_artifact(self, artifact_id: str) -> bool:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        """
                        WITH deleted_artifact AS (
                            UPDATE artifacts
                            SET is_active = false,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE id = CAST(:id AS uuid)
                                AND is_active = true
                            RETURNING id
                        ),
                        deactivated_assignments AS (
                            UPDATE agent_artifacts
                            SET is_active = false,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE artifact_id IN (SELECT id FROM deleted_artifact)
                            RETURNING artifact_id
                        )
                        SELECT
                            EXISTS(SELECT 1 FROM deleted_artifact) AS deleted,
                            (SELECT COUNT(*) FROM deactivated_assignments) AS deactivated_assignments;
                        """
                    ),
                    {"id": artifact_id},
                )
                row = result.one_or_none()
                if row is None:
                    await session.commit()
                    return False
                deleted = bool(row.deleted)
                deactivated_assignments = int(row.deactivated_assignments)
                await session.commit()
                if deleted:
                    logger.info(
                        f"Deleted artifact {artifact_id!r} and deactivated {deactivated_assignments} agent assignments",
                        event="artifact_deleted",
                        data={
                            "artifact_id": artifact_id,
                            "deactivated_assignments": deactivated_assignments,
                        },
                    )
                return deleted
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete artifact {artifact_id!r}: {e}")
            raise

    async def set_db_artifact_available(self, artifact_id: str, available: bool) -> dict[str, Any] | None:
        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text(
                        "UPDATE artifacts SET enabled = :enabled, updated_at = CURRENT_TIMESTAMP "
                        "WHERE id = CAST(:id AS uuid) AND is_active = true"
                    ),
                    {"id": artifact_id, "enabled": available},
                )
                await session.commit()
            return await self.get_db_artifact(id=artifact_id, include_disabled=True)
        except SQLAlchemyError as e:
            logger.error(f"Failed to set artifact {artifact_id!r} available={available}: {e}")
            raise

    # ==========================================================================
    # Mention type catalog CRUD (mention_types table).
    # ==========================================================================

    async def upsert_db_mention_type(
        self,
        *,
        id: str,
        key: str,
        label: str,
        description: str = "",
        trigger: str = "@",
        icon: str = "keyword-tag",
        icon_color: str = "gray",
        provider_key: str = "static",
        source_config: dict[str, Any] | None = None,
        display_config: dict[str, Any] | None = None,
        drawer_config: dict[str, Any] | None = None,
        enrichment_config: dict[str, Any] | None = None,
        is_enabled: bool = True,
        created_by_user_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            async with self.async_session_factory() as session:
                await self._upsert_catalog_row(
                    session,
                    table="mention_types",
                    row_id=id,
                    fields={
                        "key": key,
                        "label": label,
                        "description": description,
                        "trigger": trigger,
                        "icon": icon,
                        "icon_color": icon_color,
                        "provider_key": provider_key,
                        "source_config": json.dumps(source_config or {}),
                        "display_config": json.dumps(display_config or {}),
                        "drawer_config": json.dumps(drawer_config or {}),
                        "enrichment_config": json.dumps(enrichment_config or {}),
                        "is_enabled": is_enabled,
                        "created_by_user_id": created_by_user_id,
                        "is_active": True,
                    },
                    jsonb_fields=frozenset({"source_config", "display_config", "drawer_config", "enrichment_config"}),
                    update_fields=frozenset(
                        {
                            "key",
                            "label",
                            "description",
                            "trigger",
                            "icon",
                            "icon_color",
                            "provider_key",
                            "source_config",
                            "display_config",
                            "drawer_config",
                            "enrichment_config",
                            "is_enabled",
                            "is_active",
                        }
                    ),
                )
                await session.commit()
            return await self.get_db_mention_type(id=id) or {}
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert mention type {id!r}: {e}")
            raise

    async def get_db_mention_type(self, *, id: str | None = None, key: str | None = None) -> dict[str, Any] | None:
        if not (id or key):
            raise ValueError("get_db_mention_type requires id= or key=")
        cols = (
            "id::text, key, label, description, trigger, icon, icon_color, provider_key, "
            "source_config, display_config, drawer_config, enrichment_config, "
            "is_enabled, created_by_user_id, created_at, updated_at"
        )
        try:
            async with self.async_session_factory() as session:
                if id:
                    result = await session.execute(
                        text(f"SELECT {cols} FROM mention_types WHERE id = CAST(:id AS uuid) AND is_active = true"),
                        {"id": id},
                    )
                else:
                    result = await session.execute(
                        text(f"SELECT {cols} FROM mention_types WHERE key = :key AND is_active = true"),
                        {"key": key},
                    )
                row = result.fetchone()
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get mention type ({id=}, {key=}): {e}")
            raise

    async def list_db_mention_types(self) -> list[dict[str, Any]]:
        cols = (
            "id::text, key, label, description, trigger, icon, icon_color, provider_key, "
            "source_config, display_config, drawer_config, enrichment_config, "
            "is_enabled, created_by_user_id, created_at, updated_at"
        )
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(f"SELECT {cols} FROM mention_types WHERE is_active = true ORDER BY key")
                )
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list mention types: {e}")
            raise

    async def create_db_mention_type(
        self,
        *,
        key: str,
        label: str,
        description: str = "",
        trigger: str = "@",
        icon: str = "keyword-tag",
        icon_color: str = "gray",
        provider_key: str = "static",
        source_config: dict[str, Any] | None = None,
        display_config: dict[str, Any] | None = None,
        drawer_config: dict[str, Any] | None = None,
        enrichment_config: dict[str, Any] | None = None,
        is_enabled: bool = True,
        created_by_user_id: str | None,
    ) -> dict[str, Any]:
        return await self.upsert_db_mention_type(
            id=str(uuid.uuid4()),
            key=key,
            label=label,
            description=description,
            trigger=trigger,
            icon=icon,
            icon_color=icon_color,
            provider_key=provider_key,
            source_config=source_config,
            display_config=display_config,
            drawer_config=drawer_config,
            enrichment_config=enrichment_config,
            is_enabled=is_enabled,
            created_by_user_id=created_by_user_id,
        )

    async def update_db_mention_type(
        self,
        mention_type_id: str,
        *,
        label: str | None = None,
        description: str | None = None,
        trigger: str | None = None,
        icon: str | None = None,
        icon_color: str | None = None,
        provider_key: str | None = None,
        source_config: dict[str, Any] | None = None,
        display_config: dict[str, Any] | None = None,
        drawer_config: dict[str, Any] | None = None,
        enrichment_config: dict[str, Any] | None = None,
        is_enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        params: dict[str, Any] = {"id": mention_type_id}
        for column, value in (
            ("label", label),
            ("description", description),
            ("trigger", trigger),
            ("icon", icon),
            ("icon_color", icon_color),
            ("provider_key", provider_key),
        ):
            if value is not None:
                sets.append(f"{column} = :{column}")
                params[column] = value
        for column, value in (
            ("source_config", source_config),
            ("display_config", display_config),
            ("drawer_config", drawer_config),
            ("enrichment_config", enrichment_config),
        ):
            if value is not None:
                sets.append(f"{column} = CAST(:{column} AS jsonb)")
                params[column] = json.dumps(value)
        if is_enabled is not None:
            sets.append("is_enabled = :is_enabled")
            params["is_enabled"] = is_enabled
        if not sets:
            return await self.get_db_mention_type(id=mention_type_id)
        sets.append("updated_at = CURRENT_TIMESTAMP")

        try:
            async with self.async_session_factory() as session:
                await session.execute(
                    text(
                        f"UPDATE mention_types SET {', '.join(sets)} WHERE id = CAST(:id AS uuid) AND is_active = true"
                    ),
                    params,
                )
                await session.commit()
            return await self.get_db_mention_type(id=mention_type_id)
        except SQLAlchemyError as e:
            logger.error(f"Failed to update mention type {mention_type_id!r}: {e}")
            raise

    async def delete_db_mention_type(self, mention_type_id: str) -> bool:
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        "UPDATE mention_types SET is_active = false, updated_at = CURRENT_TIMESTAMP "
                        "WHERE id = CAST(:id AS uuid) AND is_active = true"
                    ),
                    {"id": mention_type_id},
                )
                await session.commit()
                return result.rowcount > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete mention type {mention_type_id!r}: {e}")
            raise

    async def search_conversations(
        self,
        query: str,
        limit: int = 20,
        user_id: str | None = None,
        agent_id: str | None = None,
        attention_user_id: str | None = None,
        exclude_origin_type: str | None = None,
        min_score: float = 0.0,
    ) -> list[ConversationData]:
        """Search conversations by content using Postgres full-text search.

        Ranks conversations by the best ``ts_rank`` against any visible
        ``conversation_parts.content_tsvector`` row. Title matches use a
        prefix-trigram-style ``ILIKE`` fallback OR'd in so renaming a
        conversation still surfaces it for short queries even when none of
        the parts cleared ``min_score``.

        ``agent_id`` is threaded through to ``_conversation_list_filters`` so
        a caller scoping to one agent (the memory tools) cannot match
        conversations another agent ran with the same user. ``min_score``
        applies to the part-level ``ts_rank``; title-only matches are not
        score-gated.
        """
        try:
            async with self.async_session_factory() as session:
                scoped_user_id = _validate_optional_scope_filter(user_id, "user_id")
                scoped_agent_id = _validate_optional_scope_filter(agent_id, "agent_id")
                search_text = query.strip()
                if not search_text:
                    return []

                ranked = await self._fts_rank_conversation_parts(
                    session,
                    search_text,
                    limit=limit * 2,
                    user_id=scoped_user_id,
                    agent_id=scoped_agent_id,
                    min_score=min_score,
                    exclude_origin_type=exclude_origin_type,
                )
                ranked_ids = [row["conversation_id"] for row in ranked]

                scope_filters = self._conversation_list_filters(
                    user_id=scoped_user_id,
                    agent_id=scoped_agent_id,
                    exclude_origin_type=exclude_origin_type,
                )

                escaped_title = search_text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                title_match = Conversation.title.ilike(f"%{escaped_title}%", escape="\\")

                # Score-ranked path: hydrate every FTS-ranked conversation that
                # passes scope, then walk ``ranked`` in score-DESC order. The
                # outer LIMIT lives in Python so a high-score row with an old
                # ``updated_at`` cannot be evicted by a low-score recent row.
                ranked_by_id: dict[str, Conversation] = {}
                if ranked_ids:
                    ranked_stmt = select(Conversation).where(and_(*scope_filters, Conversation.id.in_(ranked_ids)))
                    ranked_result = await session.execute(ranked_stmt)
                    ranked_by_id = {row.id: row for row in ranked_result.scalars().all()}

                ordered: list[Conversation] = []
                for row in ranked:
                    conv = ranked_by_id.get(row["conversation_id"])
                    if conv is None:
                        # Filtered out by scope (user/agent/origin) — skip.
                        continue
                    ordered.append(conv)
                    if len(ordered) >= limit:
                        break

                # Title-only fallback for renamed conversations whose parts
                # never cleared ``min_score``. Backfills remaining slots in
                # ``updated_at`` order, score=0. Exclude the ids already in
                # ``ordered`` so a conversation that both FTS-ranked AND
                # title-matched can't appear twice — using ``ordered`` (not
                # ``ranked_ids``) means a row dropped by scope at hydration
                # still has a chance to come back via the title path.
                if len(ordered) < limit:
                    remaining = limit - len(ordered)
                    ordered_ids = [conv.id for conv in ordered]
                    title_only_filter = (
                        and_(title_match, Conversation.id.notin_(ordered_ids)) if ordered_ids else title_match
                    )
                    title_stmt = (
                        select(Conversation)
                        .where(and_(*scope_filters, title_only_filter))
                        .order_by(desc(Conversation.updated_at))
                        .limit(remaining)
                    )
                    title_result = await session.execute(title_stmt)
                    ordered.extend(title_result.scalars().all())

                return await self._list_conversation_data_with_run_flags(
                    session,
                    ordered,
                    include_message_counts=False,
                    attention_user_id=attention_user_id,
                )

        except SQLAlchemyError as e:
            logger.error(f"Failed to search conversations: {e}")
            raise

    async def search_conversations_for_recall(
        self,
        query: str,
        *,
        user_id: str,
        agent_id: str,
        limit: int = 5,
        min_score: float = 0.0,
        exclude_origin_type: str | None = None,
    ) -> list[ConversationRecallMatch]:
        """FTS-rank conversations + their best-matching anchor part for recall.

        Returns one ``ConversationRecallMatch`` per conversation, ordered by
        the best part-level ``ts_rank``. The tool layer uses ``anchor_seq``
        as the centre of the ±5 message reconstruction window — replacing
        the in-Python anchor scoring that lived in
        ``tools/conversations/search_past_conversations.py``.

        Per-agent scoping is enforced via ``agent_id`` — both args are
        required (the recall path always knows the active agent).
        """
        search_text = query.strip()
        if not search_text:
            return []
        scoped_user_id = _validate_optional_scope_filter(user_id, "user_id")
        scoped_agent_id = _validate_optional_scope_filter(agent_id, "agent_id")
        try:
            async with self.async_session_factory() as session:
                ranked = await self._fts_rank_conversation_parts(
                    session,
                    search_text,
                    limit=limit,
                    user_id=scoped_user_id,
                    agent_id=scoped_agent_id,
                    min_score=min_score,
                    exclude_origin_type=exclude_origin_type,
                )
                if not ranked:
                    return []
                ranked_ids = [row["conversation_id"] for row in ranked]

                conditions = [
                    *self._conversation_list_filters(
                        user_id=scoped_user_id,
                        agent_id=scoped_agent_id,
                        exclude_origin_type=exclude_origin_type,
                    ),
                    Conversation.id.in_(ranked_ids),
                ]
                conv_rows = (await session.execute(select(Conversation).where(and_(*conditions)))).scalars().all()
                conv_by_id = {row.id: row for row in conv_rows}

                matches: list[ConversationRecallMatch] = []
                for row in ranked:
                    conv = conv_by_id.get(row["conversation_id"])
                    if conv is None:
                        # Filtered out by user/agent/origin scope — skip.
                        continue
                    matches.append(
                        ConversationRecallMatch(
                            conversation=self._conversation_to_data(conv),
                            anchor_seq=int(row["anchor_seq"]),
                            score=float(row["score"]),
                        )
                    )
                    if len(matches) >= limit:
                        break
                return matches

        except SQLAlchemyError as e:
            logger.error(f"Failed to recall conversations for {user_id}/{agent_id}: {e}")
            raise

    async def _fts_rank_conversation_parts(
        self,
        session: AsyncSession,
        query: str,
        *,
        limit: int,
        user_id: str | None = None,
        agent_id: str | None = None,
        min_score: float,
        exclude_origin_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return one (conversation_id, anchor_seq, score) row per conversation.

        Filters parts to the same visibility surface the legacy ILIKE search
        applied: active-view rows, root-level user/agent_text parts, with
        ``extra_metadata`` flags ``ui_hidden`` / ``hidden`` / ``injected`` not
        set to a runtime-truthy value. Within each conversation, the highest-
        scoring part wins via ``DISTINCT ON``.

        Conversation-level filters (``c.is_active``, grant scope,
        agent scope, origin-type exclude) are pushed into the FTS JOIN so PG can
        skip ranking parts from conversations the caller isn't allowed to
        see and so rows returned to the caller already match the visibility
        rules enforced by ``_conversation_list_filters``. ``exclude_origin_type``
        accepts a comma-separated list and is matched against ``c.origin_type``.

        ``limit`` caps the number of ranked conversations returned so a
        common-term query against a large corpus doesn't materialise one
        row per matching conversation in Python before the caller truncates.

        ``min_score`` is a required float — callers that want no floor pass
        ``0.0`` so ``ts_rank`` always clears it.

        ``DISTINCT ON`` requires the leading ORDER BY column to match the
        distinct key, so the score-ordered LIMIT is applied via a wrapping
        SELECT rather than directly on the DISTINCT query.
        """
        excluded_origin_types = [part.strip() for part in (exclude_origin_type or "").split(",") if part.strip()]
        result = await session.execute(
            text(
                f"""
                SELECT conversation_id, anchor_seq, score
                FROM (
                    SELECT DISTINCT ON (cp.conversation_id)
                        cp.conversation_id,
                        cp.seq AS anchor_seq,
                        ts_rank(cp.content_tsvector, {FTS_QUERY_TSQUERY_SQL}) AS score
                    FROM conversation_parts cp
                    JOIN conversations c ON c.id = cp.conversation_id
                    WHERE {visible_root_message_sql("cp")}
                      AND cp.content_tsvector @@ {FTS_QUERY_TSQUERY_SQL}
                      AND ts_rank(cp.content_tsvector, {FTS_QUERY_TSQUERY_SQL}) >= CAST(:min_score AS double precision)
                      AND c.is_active = TRUE
                      AND (
                          CAST(:user_id AS TEXT) IS NULL
                          OR EXISTS (
                              SELECT 1
                              FROM conversation_grants cg
                              WHERE cg.conversation_id = c.id
                                AND cg.revoked_at IS NULL
                                AND cg.access_level IN ('viewer', 'editor', 'owner')
                                AND (
                                    (cg.grantee_type = 'user' AND cg.grantee_id = :user_id)
                                    OR (cg.grantee_type = 'tenant' AND cg.grantee_id = '*')
                                )
                          )
                      )
                      AND (CAST(:agent_id AS TEXT) IS NULL OR c.agent_id = :agent_id)
                      AND (
                          CAST(:excluded_origin_types AS TEXT[]) IS NULL
                          OR c.origin_type IS NULL
                          OR NOT (c.origin_type = ANY(CAST(:excluded_origin_types AS TEXT[])))
                      )
                    ORDER BY cp.conversation_id, score DESC, cp.seq ASC
                ) ranked
                ORDER BY score DESC
                LIMIT :limit
                """
            ),
            {
                "query": query,
                "min_score": min_score,
                "user_id": user_id,
                "agent_id": agent_id,
                "excluded_origin_types": excluded_origin_types or None,
                "limit": limit,
            },
        )
        return [dict(r) for r in result.mappings().all()]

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
        """Create or atomically deep-merge user settings.

        Args:
            user_id: Auth0 user ID string
            settings: Partial settings dictionary
        """
        try:
            async with self.async_session_factory() as session:
                now = utc_now_naive()
                async with session.begin():
                    await session.execute(
                        pg_insert(UserSettings)
                        .values(
                            user_id=user_id,
                            settings={},
                            created_at=now,
                            updated_at=now,
                        )
                        .on_conflict_do_nothing(index_elements=[UserSettings.user_id])
                    )
                    stmt = select(UserSettings).where(UserSettings.user_id == user_id).with_for_update()
                    result = await session.execute(stmt)
                    db_settings = result.scalar_one_or_none()
                    if db_settings is None:
                        raise ValueError(f"User settings row not found after insert for {user_id}")
                    existing_settings = db_settings.settings if isinstance(db_settings.settings, dict) else {}
                    db_settings.settings = _deep_merge_settings(existing_settings, settings)
                    db_settings.updated_at = now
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
        static_block_ids: list[str],
        dynamic_block_ids: list[str],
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
                    db_config.static_block_ids = static_block_ids
                    db_config.dynamic_block_ids = dynamic_block_ids
                    db_config.custom_instructions = custom_instructions
                    db_config.created_by_user_id = created_by_user_id
                    db_config.updated_at = now
                else:
                    # Set timestamps explicitly; model's default=func.now() is not
                    # reliably fetched via eager_defaults RETURNING (SA #7438).
                    db_config = PromptConfig(
                        agent_id=agent_id,
                        user_id=user_id,
                        static_block_ids=static_block_ids,
                        dynamic_block_ids=dynamic_block_ids,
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

    # Prompt block operations
    async def create_prompt_block(
        self,
        *,
        name: str,
        description: str,
        message: str,
        block_type: str,
        mode: str,
        scope: str,
        tags: list[str],
        order: int | None,
        ttl: int | None,
        agents: list[str],
        body: str | None,
        enabled: bool,
        created_by_user_id: str | None,
    ) -> PromptBlockData:
        try:
            async with self.async_session_factory() as session:
                now = utc_now_naive()
                db_block = PromptBlock(
                    id=uuid.uuid4(),
                    name=name,
                    description=description,
                    message=message,
                    block_type=block_type,
                    mode=mode,
                    scope=scope,
                    tags=tags,
                    order_index=order,
                    ttl=ttl,
                    agents=agents,
                    body=body,
                    previous=None,
                    enabled=enabled,
                    created_by_user_id=created_by_user_id,
                    created_at=now,
                    updated_at=now,
                    is_active=True,
                )
                session.add(db_block)
                await session.commit()
                return self._prompt_block_to_data(db_block)
        except SQLAlchemyError as e:
            logger.error(f"Failed to create prompt block {name!r}: {e}")
            raise

    async def get_prompt_block(self, name: str) -> PromptBlockData | None:
        try:
            async with self.async_session_factory() as session:
                stmt = select(PromptBlock).where(PromptBlock.name == name, PromptBlock.is_active.is_(True))
                result = await session.execute(stmt)
                db_block = result.scalar_one_or_none()
                return self._prompt_block_to_data(db_block) if db_block else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get prompt block {name!r}: {e}")
            raise

    async def list_prompt_blocks(self, agent_name: str | None = None) -> list[PromptBlockData]:
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(PromptBlock)
                    .where(PromptBlock.is_active.is_(True))
                    .order_by(PromptBlock.order_index.asc().nulls_last(), PromptBlock.name.asc())
                )
                if agent_name is not None:
                    stmt = stmt.where(or_(PromptBlock.agents == [], PromptBlock.agents.contains([agent_name])))
                result = await session.execute(stmt)
                return [self._prompt_block_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list prompt blocks for agent_name={agent_name!r}: {e}")
            raise

    async def update_prompt_block(self, name: str, updates: dict[str, Any]) -> PromptBlockData | None:
        if not updates:
            return await self.get_prompt_block(name)
        column_updates = {
            "description": "description",
            "message": "message",
            "type": "block_type",
            "block_type": "block_type",
            "mode": "mode",
            "scope": "scope",
            "tags": "tags",
            "order": "order_index",
            "ttl": "ttl",
            "agents": "agents",
            "body": "body",
            "enabled": "enabled",
        }
        try:
            async with self.async_session_factory() as session:
                stmt = select(PromptBlock).where(PromptBlock.name == name, PromptBlock.is_active.is_(True))
                result = await session.execute(stmt)
                db_block = result.scalar_one_or_none()
                if db_block is None:
                    return None
                db_block.previous = self._prompt_block_previous_payload(db_block)
                for key, value in updates.items():
                    column = column_updates.get(key)
                    if column is not None:
                        setattr(db_block, column, value)
                db_block.updated_at = utc_now_naive()
                await session.commit()
                return self._prompt_block_to_data(db_block)
        except SQLAlchemyError as e:
            logger.error(f"Failed to update prompt block {name!r}: {e}")
            raise

    async def delete_prompt_block(self, name: str) -> bool:
        try:
            async with self.async_session_factory() as session:
                stmt = select(PromptBlock).where(PromptBlock.name == name, PromptBlock.is_active.is_(True))
                result = await session.execute(stmt)
                db_block = result.scalar_one_or_none()
                if db_block is None:
                    return False
                db_block.is_active = False
                db_block.enabled = False
                db_block.updated_at = utc_now_naive()
                await session.commit()
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete prompt block {name!r}: {e}")
            raise

    # Access control operations
    async def verify_conversation_access(
        self,
        conversation_id: str,
        user_id: str | None = None,
        *,
        required_access_level: str = "viewer",
    ) -> bool:
        """Verify a conversation exists and, when a user is supplied, has a sufficient grant."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Conversation.id).where(Conversation.id == conversation_id)
                if user_id:
                    stmt = stmt.where(
                        self._conversation_grant_exists(
                            user_id=user_id,
                            required_access_level=required_access_level,
                        )
                    )
                result = await session.execute(stmt)
                return result.scalar_one_or_none() is not None
        except SQLAlchemyError as e:
            logger.error(
                f"Failed to verify conversation access conversation_id={conversation_id} user_id={user_id} error={e}"
            )
            raise

    async def mark_conversation_read(self, conversation_id: str, user_id: str) -> datetime | None:
        """Stamp per-user ``last_read_at`` for a grant-visible conversation."""
        try:
            async with self.async_session_factory() as session:
                now = utc_now_naive()
                access_stmt = select(Conversation.id).where(
                    Conversation.id == conversation_id,
                    Conversation.is_active,
                    self._conversation_grant_exists(user_id=user_id, required_access_level="viewer"),
                )
                if (await session.execute(access_stmt)).scalar_one_or_none() is None:
                    await session.commit()
                    return None

                await session.execute(
                    pg_insert(ConversationUserState)
                    .values(
                        id=self._user_state_id(conversation_id, user_id),
                        conversation_id=conversation_id,
                        user_id=user_id,
                        last_read_at=now,
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[ConversationUserState.conversation_id, ConversationUserState.user_id],
                        set_={
                            "last_read_at": now,
                            "updated_at": now,
                        },
                    )
                )

                await session.commit()
                return now
        except SQLAlchemyError as e:
            logger.error(
                f"Failed to mark conversation read conversation_id={conversation_id} user_id={user_id} error={e}"
            )
            raise

    async def _conversation_has_active_agent_run(
        self,
        session: AsyncSession,
        conversation_id: str,
    ) -> bool:
        stmt = select(
            exists().where(
                ConversationRun.conversation_id == conversation_id,
                ConversationRun.status.in_(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
            )
        )
        result = await session.execute(stmt)
        return bool(result.scalar_one())

    async def _conversation_ids_with_active_agent_run(
        self,
        session: AsyncSession,
        conversation_ids: list[str],
    ) -> set[str]:
        """Distinct conversation IDs with a root run in ``CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES``."""
        if not conversation_ids:
            return set()
        stmt = (
            select(ConversationRun.conversation_id)
            .where(
                ConversationRun.conversation_id.in_(conversation_ids),
                ConversationRun.status.in_(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
            )
            .distinct()
        )
        result = await session.execute(stmt)
        return {row[0] for row in result.all()}

    async def _conversation_message_counts(
        self,
        session: AsyncSession,
        conversation_ids: list[str],
    ) -> dict[str, int]:
        """Visible flat user/assistant message counts for a page of conversations."""
        if not conversation_ids:
            return {}
        message_filter = and_(
            ConversationPart.conversation_id.in_(conversation_ids),
            *visible_root_message_part_filter(),
        )
        stmt = (
            select(ConversationPart.conversation_id, func.count().label("count"))
            .where(message_filter)
            .group_by(ConversationPart.conversation_id)
        )
        result = await session.execute(stmt)
        return {str(conversation_id): int(count) for conversation_id, count in result.all()}

    async def _conversation_attention_statuses(
        self,
        session: AsyncSession,
        conversation_ids: list[str],
        *,
        user_id: str | None = None,
    ) -> dict[str, str]:
        """Priority active attention marker per conversation for a page of conversations."""
        if not conversation_ids:
            return {}
        clauses: list[Any] = [
            ConversationMarker.conversation_id.in_(conversation_ids),
            ConversationMarker.state == "active",
            ConversationMarker.kind.in_(CONVERSATION_ATTENTION_PRIORITIES),
        ]
        if user_id is None:
            clauses.append(ConversationMarker.user_id.is_(None))
        else:
            clauses.append(or_(ConversationMarker.user_id == user_id, ConversationMarker.user_id.is_(None)))

        result = await session.execute(
            select(ConversationMarker.conversation_id, ConversationMarker.kind).where(and_(*clauses))
        )
        priority = {kind: index for index, kind in enumerate(CONVERSATION_ATTENTION_PRIORITIES)}
        statuses: dict[str, str] = {}
        for conversation_id, kind in result.all():
            conversation_key = str(conversation_id)
            existing = statuses.get(conversation_key)
            if existing is None or priority[kind] < priority[existing]:
                statuses[conversation_key] = str(kind)
        return statuses

    async def _conversation_read_states(
        self,
        session: AsyncSession,
        conversation_ids: list[str],
        *,
        user_id: str | None,
    ) -> dict[str, datetime]:
        if not conversation_ids or not user_id:
            return {}
        result = await session.execute(
            select(ConversationUserState.conversation_id, ConversationUserState.last_read_at).where(
                ConversationUserState.conversation_id.in_(conversation_ids),
                ConversationUserState.user_id == user_id,
            )
        )
        return {
            str(conversation_id): last_read_at
            for conversation_id, last_read_at in result.all()
            if isinstance(last_read_at, datetime)
        }

    async def _conversation_access_levels(
        self,
        session: AsyncSession,
        conversation_ids: list[str],
        *,
        user_id: str | None,
    ) -> dict[str, str]:
        if not conversation_ids or not user_id:
            return {}
        result = await session.execute(
            select(ConversationGrant.conversation_id, ConversationGrant.access_level).where(
                ConversationGrant.conversation_id.in_(conversation_ids),
                ConversationGrant.revoked_at.is_(None),
                or_(
                    and_(ConversationGrant.grantee_type == "user", ConversationGrant.grantee_id == user_id),
                    and_(
                        ConversationGrant.grantee_type == "tenant",
                        ConversationGrant.grantee_id == CONVERSATION_TENANT_GRANTEE_ID,
                    ),
                ),
            )
        )
        levels: dict[str, str] = {}
        for conversation_id, access_level in result.all():
            key = str(conversation_id)
            existing = levels.get(key)
            if (
                existing is None
                or CONVERSATION_GRANT_ACCESS_ORDER[str(access_level)] > CONVERSATION_GRANT_ACCESS_ORDER[existing]
            ):
                levels[key] = str(access_level)
        return levels

    async def _list_conversation_data_with_run_flags(
        self,
        session: AsyncSession,
        conversations: list[Conversation],
        *,
        include_message_counts: bool = True,
        attention_user_id: str | None = None,
    ) -> list[ConversationData]:
        conv_ids = [c.id for c in conversations]
        busy_ids = await self._conversation_ids_with_active_agent_run(session, conv_ids)
        message_counts = await self._conversation_message_counts(session, conv_ids) if include_message_counts else {}
        read_states = await self._conversation_read_states(session, conv_ids, user_id=attention_user_id)
        access_levels = await self._conversation_access_levels(session, conv_ids, user_id=attention_user_id)
        attention_statuses = await self._conversation_attention_statuses(
            session,
            conv_ids,
            user_id=attention_user_id,
        )
        return [
            self._conversation_to_data(
                conv,
                has_active_generation=(conv.id in busy_ids),
                message_count=message_counts.get(conv.id, 0) if include_message_counts else None,
                attention_status=attention_statuses.get(conv.id),
                last_read_at=read_states.get(conv.id),
                access_level=access_levels.get(conv.id),
            )
            for conv in conversations
        ]

    # Helper methods to convert SQLAlchemy models to data classes
    def _conversation_to_data(
        self,
        db_conversation: Conversation,
        *,
        has_active_generation: bool = False,
        message_count: int | None = None,
        attention_status: str | None = None,
        last_read_at: datetime | None = None,
        access_level: str | None = None,
    ) -> ConversationData:
        return ConversationData(
            id=db_conversation.id,
            owner_user_id=db_conversation.owner_user_id,
            title=db_conversation.title,
            agent_id=db_conversation.agent_id,
            metadata=db_conversation.extra_metadata if db_conversation.extra_metadata is not None else {},
            origin_type=db_conversation.origin_type,
            origin_id=db_conversation.origin_id,
            origin_metadata=db_conversation.origin_metadata,
            last_read_at=last_read_at,
            last_message_at=db_conversation.last_message_at,
            created_at=db_conversation.created_at,
            updated_at=db_conversation.updated_at,
            is_active=db_conversation.is_active,
            replay_version=int(getattr(db_conversation, "replay_version", 0) or 0),
            has_active_generation=has_active_generation,
            message_count=message_count,
            attention_status=attention_status,
            access_level=access_level,
        )

    @staticmethod
    def _conversation_grant_to_data(db_grant: ConversationGrant) -> ConversationGrantData:
        return ConversationGrantData(
            id=db_grant.id,
            conversation_id=db_grant.conversation_id,
            grantee_type=db_grant.grantee_type,
            grantee_id=db_grant.grantee_id,
            access_level=db_grant.access_level,
            grant_source=db_grant.grant_source,
            granted_by_user_id=db_grant.granted_by_user_id,
            created_at=db_grant.created_at,
            updated_at=db_grant.updated_at,
            revoked_at=db_grant.revoked_at,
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

    def _conversation_run_to_data(self, db_run: ConversationRun) -> ConversationRunData:
        return ConversationRunData(
            id=db_run.id,
            conversation_id=db_run.conversation_id,
            message_id=db_run.message_id,
            root_call_id=db_run.root_call_id,
            user_id=db_run.user_id,
            status=db_run.status,
            started_at=db_run.started_at,
            updated_at=db_run.updated_at,
            completed_at=db_run.completed_at,
            error_info=db_run.error_info,
            metadata=db_run.extra_metadata,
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
            severity=db_marker.severity,
            value=db_marker.value,
            created_at=db_marker.created_at,
            updated_at=db_marker.updated_at,
            resolved_at=db_marker.resolved_at,
        )

    def _execution_metric_to_data(self, db_metric: ExecutionMetric) -> ExecutionMetricData:
        return ExecutionMetricData(
            id=db_metric.id,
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
        return AttachmentData(
            id=db_attachment.id,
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
        return agent_model_to_config(db_agent)

    def _user_settings_to_data(self, db_settings: UserSettings) -> UserSettingsData:
        return UserSettingsData(
            id=str(db_settings.id),
            user_id=db_settings.user_id,  # Auth0 user ID string
            settings=db_settings.settings,
            created_at=db_settings.created_at,
            updated_at=db_settings.updated_at,
        )

    def _prompt_config_to_data(self, db_config: PromptConfig) -> PromptConfigData:
        return PromptConfigData(
            id=str(db_config.id),
            agent_id=db_config.agent_id,
            user_id=db_config.user_id,
            static_block_ids=list(db_config.static_block_ids or []),
            dynamic_block_ids=list(db_config.dynamic_block_ids or []),
            custom_instructions=db_config.custom_instructions,
            created_by_user_id=db_config.created_by_user_id,
            created_at=db_config.created_at,
            updated_at=db_config.updated_at,
        )

    def _prompt_block_to_data(self, db_block: PromptBlock) -> PromptBlockData:
        return PromptBlockData(
            id=str(db_block.id),
            name=db_block.name,
            description=db_block.description or "",
            message=db_block.message,
            type=db_block.block_type,
            mode=db_block.mode,
            scope=db_block.scope,
            tags=list(db_block.tags or []),
            order=db_block.order_index,
            ttl=db_block.ttl,
            agents=list(db_block.agents or []),
            body=db_block.body,
            previous=dict(db_block.previous) if isinstance(db_block.previous, dict) else None,
            enabled=bool(db_block.enabled),
            created_by_user_id=db_block.created_by_user_id,
            created_at=db_block.created_at,
            updated_at=db_block.updated_at,
        )

    @staticmethod
    def _prompt_block_previous_payload(db_block: PromptBlock) -> dict[str, Any]:
        return {
            "description": db_block.description or "",
            "message": db_block.message,
            "type": db_block.block_type,
            "mode": db_block.mode,
            "scope": db_block.scope,
            "tags": list(db_block.tags or []),
            "order": db_block.order_index,
            "ttl": db_block.ttl,
            "agents": list(db_block.agents or []),
            "body": db_block.body,
            "enabled": bool(db_block.enabled),
        }

    # Wiki page operations

    async def get_wiki_page(self, owner_user_id: str, path: str) -> WikiPageData | None:
        """Get a user-owned wiki page by path."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(WikiPage).where(WikiPage.owner_user_id == owner_user_id, WikiPage.path == path)
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                return self._wiki_page_to_data(row) if row else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get wiki page {path} for {owner_user_id}: {e}")
            raise

    async def count_wiki_pages(self, owner_user_id: str) -> int:
        """Count wiki pages owned by a user."""
        try:
            async with self.async_session_factory() as session:
                count = await session.scalar(
                    select(func.count()).select_from(WikiPage).where(WikiPage.owner_user_id == owner_user_id)
                )
                return int(count or 0)
        except SQLAlchemyError as e:
            logger.error(f"Failed to count wiki pages for {owner_user_id}: {e}")
            raise

    async def list_wiki_page_summaries(
        self,
        owner_user_id: str,
        *,
        prefix: str | None = None,
        limit: int,
    ) -> list[WikiPageSummaryData]:
        """List lightweight wiki page metadata, optionally narrowed by path prefix."""
        limit = _validate_positive_query_limit("list_wiki_page_summaries", limit)
        try:
            async with self.async_session_factory() as session:
                root_first = case((WikiPage.path.like("%/%"), 1), else_=0)
                stmt = (
                    select(
                        WikiPage.owner_user_id,
                        WikiPage.path,
                        func.char_length(WikiPage.content).label("size_chars"),
                        WikiPage.created_at,
                        WikiPage.updated_at,
                    )
                    .where(WikiPage.owner_user_id == owner_user_id)
                    .order_by(root_first, WikiPage.path)
                )
                if prefix:
                    stmt = stmt.where(WikiPage.path.like(f"{_escape_like_pattern(prefix)}%", escape="\\"))
                stmt = stmt.limit(limit)
                result = await session.execute(stmt)
                return [
                    WikiPageSummaryData(
                        owner_user_id=row_owner_user_id,
                        path=path,
                        size_chars=int(size_chars or 0),
                        created_at=created_at,
                        updated_at=updated_at,
                    )
                    for row_owner_user_id, path, size_chars, created_at, updated_at in result.all()
                ]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list wiki page summaries for {owner_user_id}: {e}")
            raise

    async def list_wiki_directory_summaries(
        self,
        owner_user_id: str,
        *,
        limit: int,
    ) -> list[WikiDirectorySummaryData]:
        """List top-level wiki directory page counts."""
        limit = _validate_positive_query_limit("list_wiki_directory_summaries", limit)
        try:
            async with self.async_session_factory() as session:
                directory = func.split_part(WikiPage.path, "/", 1).label("name")
                result = await session.execute(
                    select(directory, func.count(WikiPage.path).label("page_count"))
                    .where(WikiPage.owner_user_id == owner_user_id, WikiPage.path.like("%/%"))
                    .group_by(directory)
                    .order_by(directory)
                    .limit(limit)
                )
                return [
                    WikiDirectorySummaryData(name=str(name), page_count=int(page_count))
                    for name, page_count in result.all()
                ]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list wiki directory summaries for {owner_user_id}: {e}")
            raise

    async def list_wiki_tree_entries(
        self,
        owner_user_id: str,
        *,
        prefix: str | None = None,
        limit: int,
    ) -> list[WikiTreeEntryData]:
        """List immediate child directories and pages under a wiki prefix."""
        limit = _validate_positive_query_limit("list_wiki_tree_entries", limit)
        prefix = prefix or ""
        try:
            async with self.async_session_factory() as session:
                if prefix:
                    escaped_prefix = f"{_escape_like_pattern(prefix)}%"
                    relative_path = func.substr(WikiPage.path, len(prefix) + 1)
                    prefix_filter = WikiPage.path.like(escaped_prefix, escape="\\")
                    directory_filter = and_(prefix_filter, relative_path.like("%/%"))
                    page_filter = and_(prefix_filter, relative_path.not_like("%/%"))
                else:
                    relative_path = WikiPage.path
                    directory_filter = WikiPage.path.like("%/%")
                    page_filter = WikiPage.path.not_like("%/%")

                directory_name = func.split_part(relative_path, "/", 1).label("name")
                directory_result = await session.execute(
                    select(directory_name, func.count(WikiPage.path).label("page_count"))
                    .where(WikiPage.owner_user_id == owner_user_id, directory_filter)
                    .group_by(directory_name)
                    .order_by(directory_name)
                    .limit(limit)
                )
                entries = [
                    WikiTreeEntryData(
                        kind="directory",
                        path=f"{prefix}{name}",
                        page_count=int(page_count),
                    )
                    for name, page_count in directory_result.all()
                ]

                page_result = await session.execute(
                    select(
                        WikiPage.owner_user_id,
                        WikiPage.path,
                        func.char_length(WikiPage.content).label("size_chars"),
                        WikiPage.created_at,
                        WikiPage.updated_at,
                    )
                    .where(WikiPage.owner_user_id == owner_user_id, page_filter)
                    .order_by(WikiPage.path)
                    .limit(limit)
                )
                entries.extend(
                    WikiTreeEntryData(
                        kind="page",
                        path=path,
                        size_chars=int(size_chars or 0),
                        created_at=created_at,
                        updated_at=updated_at,
                    )
                    for _, path, size_chars, created_at, updated_at in page_result.all()
                )

                entries.sort(key=lambda entry: (entry.kind != "directory", entry.path))
                return entries[:limit]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list wiki tree entries for {owner_user_id}: {e}")
            raise

    async def search_wiki_page_candidates(
        self,
        owner_user_id: str,
        query: str,
        *,
        prefix: str | None = None,
        limit: int,
    ) -> list[WikiPageData]:
        """Return wiki pages whose path or content contains ``query`` case-insensitively."""
        limit = _validate_positive_query_limit("search_wiki_page_candidates", limit)
        if not isinstance(query, str) or not query:
            raise ValueError("search_wiki_page_candidates: query must be a non-empty string")
        if query != query.strip():
            raise ValueError("search_wiki_page_candidates: query cannot include leading or trailing whitespace")
        try:
            pattern = f"%{_escape_like_pattern(query)}%"
            async with self.async_session_factory() as session:
                stmt = (
                    select(WikiPage)
                    .where(WikiPage.owner_user_id == owner_user_id)
                    .where(
                        or_(
                            WikiPage.path.ilike(pattern, escape="\\"),
                            WikiPage.content.ilike(pattern, escape="\\"),
                        )
                    )
                    .order_by(WikiPage.path)
                    .limit(limit)
                )
                if prefix:
                    stmt = stmt.where(WikiPage.path.like(f"{_escape_like_pattern(prefix)}%", escape="\\"))
                result = await session.execute(stmt)
                return [self._wiki_page_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to search wiki page candidates for {owner_user_id}: {e}")
            raise

    async def upsert_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        content: str,
        *,
        expected_updated_at: datetime | None = None,
        check_cas: bool = False,
    ) -> WikiPageData | None:
        """Create or update a wiki page, optionally guarded by ``updated_at`` CAS."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(WikiPage)
                    .where(WikiPage.owner_user_id == owner_user_id, WikiPage.path == path)
                    .with_for_update()
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()

                if check_cas:
                    expected_present = expected_updated_at is not None
                    if (row is not None) != expected_present:
                        return None
                    if row is not None and row.updated_at != expected_updated_at:
                        return None

                now = utc_now_naive()
                if row:
                    row.content = content
                    row.updated_at = now
                else:
                    row = WikiPage(
                        owner_user_id=owner_user_id,
                        path=path,
                        content=content,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(row)

                await session.commit()
                return self._wiki_page_to_data(row)
        except IntegrityError:
            if check_cas and expected_updated_at is None:
                return None
            raise
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert wiki page {path} for {owner_user_id}: {e}")
            raise

    async def delete_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        *,
        expected_updated_at: datetime,
    ) -> bool | None:
        """Delete a wiki page guarded by ``updated_at`` CAS."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(WikiPage)
                    .where(WikiPage.owner_user_id == owner_user_id, WikiPage.path == path)
                    .with_for_update()
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                if row is None:
                    return False
                if row.updated_at != expected_updated_at:
                    return None

                await session.delete(row)
                await session.commit()
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete wiki page {path} for {owner_user_id}: {e}")
            raise

    def _wiki_page_to_data(self, row: WikiPage) -> WikiPageData:
        return WikiPageData(
            owner_user_id=row.owner_user_id,
            path=row.path,
            content=row.content,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    # Memory operations

    async def get_memory(self, owner_user_id: str, memory_id: str) -> MemoryData | None:
        """Get an active memory by id."""
        try:
            async with self.async_session_factory() as session:
                memory_uuid = uuid.UUID(memory_id)
                stmt = select(Memory).where(
                    Memory.owner_user_id == owner_user_id,
                    Memory.id == memory_uuid,
                    Memory.deleted_at.is_(None),
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                return self._memory_to_data(row) if row else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get memory {memory_id} for {owner_user_id}: {e}")
            raise

    async def create_memory(
        self,
        owner_user_id: str,
        scope: str,
        agent_id: str | None,
        kind: str,
        content: str,
    ) -> MemoryData:
        """Create a memory row."""
        try:
            async with self.async_session_factory() as session:
                now = utc_now_naive()
                row = Memory(
                    owner_user_id=owner_user_id,
                    scope=scope,
                    agent_id=agent_id,
                    kind=kind,
                    content=content,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                await session.commit()
                return self._memory_to_data(row)
        except SQLAlchemyError as e:
            logger.error(f"Failed to create memory for {owner_user_id}/{scope}/{kind}: {e}")
            raise

    async def update_memory(
        self,
        owner_user_id: str,
        memory_id: str,
        *,
        content: str | None = None,
        kind: str | None = None,
    ) -> MemoryData | None:
        """Update an active memory by id."""
        try:
            async with self.async_session_factory() as session:
                memory_uuid = uuid.UUID(memory_id)
                stmt = (
                    select(Memory)
                    .where(
                        Memory.owner_user_id == owner_user_id,
                        Memory.id == memory_uuid,
                        Memory.deleted_at.is_(None),
                    )
                    .with_for_update()
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                if not row:
                    return None

                if content is not None:
                    row.content = content
                if kind is not None:
                    row.kind = kind
                row.updated_at = utc_now_naive()
                await session.commit()
                return self._memory_to_data(row)
        except SQLAlchemyError as e:
            logger.error(f"Failed to update memory {memory_id} for {owner_user_id}: {e}")
            raise

    async def list_memories(
        self,
        owner_user_id: str,
        *,
        scope: str | None = None,
        agent_id: str | None = None,
        kind: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[MemoryData]:
        """List active memories for a user, optionally filtered by scope/kind."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Memory).where(
                    Memory.owner_user_id == owner_user_id,
                    Memory.deleted_at.is_(None),
                )
                if scope:
                    stmt = stmt.where(Memory.scope == scope)
                if agent_id:
                    stmt = stmt.where(Memory.agent_id == agent_id)
                if kind:
                    stmt = stmt.where(Memory.kind == kind)
                stmt = stmt.order_by(
                    case((Memory.kind == "core", 0), else_=1),
                    case((Memory.scope == "user", 0), else_=1),
                    desc(Memory.updated_at),
                )
                if offset:
                    stmt = stmt.offset(offset)
                if limit is not None:
                    stmt = stmt.limit(limit)
                result = await session.execute(stmt)
                return [self._memory_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list memories for {owner_user_id}: {e}")
            raise

    async def count_memories(
        self,
        owner_user_id: str,
        *,
        scope: str | None = None,
        agent_id: str | None = None,
        kind: str | None = None,
    ) -> int:
        """Count active memories for a user, optionally filtered by scope/kind."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(func.count())
                    .select_from(Memory)
                    .where(
                        Memory.owner_user_id == owner_user_id,
                        Memory.deleted_at.is_(None),
                    )
                )
                if scope:
                    stmt = stmt.where(Memory.scope == scope)
                if agent_id:
                    stmt = stmt.where(Memory.agent_id == agent_id)
                if kind:
                    stmt = stmt.where(Memory.kind == kind)
                result = await session.execute(stmt)
                return int(result.scalar() or 0)
        except SQLAlchemyError as e:
            logger.error(f"Failed to count memories for {owner_user_id}: {e}")
            raise

    async def delete_memory(self, owner_user_id: str, memory_id: str) -> bool:
        """Soft-delete an active memory."""
        try:
            async with self.async_session_factory() as session:
                memory_uuid = uuid.UUID(memory_id)
                stmt = (
                    select(Memory)
                    .where(
                        Memory.owner_user_id == owner_user_id,
                        Memory.id == memory_uuid,
                        Memory.deleted_at.is_(None),
                    )
                    .with_for_update()
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                if not row:
                    return False
                now = utc_now_naive()
                row.deleted_at = now
                row.updated_at = now
                await session.commit()
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete memory {memory_id} for {owner_user_id}: {e}")
            raise

    async def apply_memory_operations(
        self,
        owner_user_id: str,
        operations: Sequence[MemoryMutationData],
    ) -> list[MemoryData]:
        """Apply memory row mutations in one transaction."""
        try:
            async with self.async_session_factory() as session, session.begin():
                target_ids = [
                    uuid.UUID(operation.id)
                    for operation in operations
                    if operation.action in {"update", "delete"} and operation.id is not None
                ]
                existing_by_id: dict[str, Memory] = {}
                if target_ids:
                    stmt = (
                        select(Memory)
                        .where(
                            Memory.owner_user_id == owner_user_id,
                            Memory.id.in_(target_ids),
                            Memory.deleted_at.is_(None),
                        )
                        .with_for_update()
                    )
                    result = await session.execute(stmt)
                    existing_by_id = {str(row.id): row for row in result.scalars().all()}
                    missing_ids = [str(target_id) for target_id in target_ids if str(target_id) not in existing_by_id]
                    if missing_ids:
                        raise ValueError(f"memory operation target not found: {', '.join(missing_ids)}")

                now = utc_now_naive()
                result_rows: list[Memory] = []
                for operation in operations:
                    if operation.action == "add":
                        if operation.kind is None or operation.content is None:
                            raise ValueError("add memory operation requires kind and content")
                        row = Memory(
                            owner_user_id=owner_user_id,
                            scope=operation.scope,
                            agent_id=operation.agent_id,
                            kind=operation.kind,
                            content=operation.content,
                            created_at=now,
                            updated_at=now,
                        )
                        session.add(row)
                        result_rows.append(row)
                    elif operation.action == "update":
                        if operation.id is None:
                            raise ValueError("update memory operation requires id")
                        row = existing_by_id[operation.id]
                        if operation.content is not None:
                            row.content = operation.content
                        if operation.kind is not None:
                            row.kind = operation.kind
                        row.updated_at = now
                        result_rows.append(row)
                    elif operation.action == "delete":
                        if operation.id is None:
                            raise ValueError("delete memory operation requires id")
                        row = existing_by_id[operation.id]
                        row.deleted_at = now
                        row.updated_at = now
                    else:
                        raise ValueError(f"unknown memory operation action {operation.action!r}")

                await session.flush()
                return [self._memory_to_data(row) for row in result_rows]
        except ValueError:
            raise
        except SQLAlchemyError as e:
            logger.error(f"Failed to apply memory operations for {owner_user_id}: {e}")
            raise

    def _memory_to_data(self, row: Memory) -> MemoryData:
        return MemoryData(
            id=str(row.id),
            owner_user_id=row.owner_user_id,
            scope=row.scope,
            agent_id=row.agent_id,
            kind=row.kind,
            content=row.content,
            created_at=row.created_at,
            updated_at=row.updated_at,
            deleted_at=row.deleted_at,
        )

    async def recall_archival_memories(
        self,
        user_id: str,
        query: str,
        *,
        agent_id: str | None = None,
        limit: int,
        min_score: float = 0.0,
    ) -> list[ArchivalMemoryMatch] | None:
        """Rank archival memories by ``ts_rank`` for ``user_id``.

        ``limit`` is required and must be a positive integer; callers own their
        public caps at the API/tool boundary.

        Returns ``None`` only when the user has zero archival memories stored;
        an empty list means "memories exist but nothing cleared ``min_score``"
        so the tool surface can tell those cases apart.
        """
        if limit <= 0:
            raise ValueError(f"recall_archival_memories: limit must be a positive integer, got {limit}")
        try:
            async with self.async_session_factory() as session:
                # Are there any memories at all? Cheaper than counting FTS
                # matches — we only need to distinguish "nothing stored"
                # (return None) from "stored but below threshold" (return []).
                user_scope = Memory.scope == "user"
                if agent_id is not None:
                    agent_scope = and_(Memory.scope == "agent", Memory.agent_id == agent_id)
                    scope_filter = or_(user_scope, agent_scope)
                else:
                    scope_filter = user_scope
                presence_stmt = (
                    select(func.count(Memory.id))
                    .where(
                        Memory.owner_user_id == user_id,
                        Memory.kind == "archival",
                        Memory.deleted_at.is_(None),
                    )
                    .where(scope_filter)
                )
                presence = (await session.execute(presence_stmt)).scalar_one()
                if not presence:
                    return None

                search_text = query.strip()

                result = await session.execute(
                    text(ARCHIVAL_RECALL_SQL),
                    {
                        "user_id": user_id,
                        "agent_id": agent_id,
                        "query": search_text,
                        "min_score": min_score,
                        "limit": limit,
                    },
                )
                rows = result.mappings().all()
                return [
                    ArchivalMemoryMatch(
                        memory_id=row["memory_id"],
                        scope=row["scope"],
                        agent_id=row["agent_id"],
                        kind=row["kind"],
                        content=row["content"],
                        # ``score`` is computed via a CASE that always returns
                        # a value (1.0 for empty query, ts_rank otherwise) —
                        # if a NULL ever appears here the query has regressed
                        # and we want the error, not a silent 0.0.
                        score=float(row["score"]),
                        updated_at=row["updated_at"],
                    )
                    for row in rows
                ]
        except SQLAlchemyError as e:
            logger.error(f"Failed to recall archival memories for {user_id}: {e}")
            raise
