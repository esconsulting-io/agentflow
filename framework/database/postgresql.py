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

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime, timezone
import json
from typing import TYPE_CHECKING, Any, cast as typing_cast
import uuid

from sqlalchemy import (
    Integer,
    Select,
    and_,
    case,
    cast,
    delete,
    desc,
    exists,
    func,
    insert,
    or_,
    select,
    text,
    true,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, array as pg_array, insert as pg_insert
from sqlalchemy.exc import IntegrityError, InvalidRequestError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker as sessionmaker, create_async_engine
from sqlalchemy.orm import defer
from sqlalchemy.orm.attributes import flag_modified, set_committed_value

from framework.artifacts.json_contract import canonical_json_hash, json_values_equal
from framework.artifacts.markers import ARTIFACT_ID_PATTERN
from framework.artifacts.specs import normalize_artifact_state
from framework.context.tool_context import EVALUATION_SERVICE_IDENTITY
from framework.database._agent_catalog_mixin import _AgentCatalogMixin
from framework.database._catalog_mixin import _ContentCatalogMixin
from framework.database._conversation_pages_mixin import _ConversationPagesMixin
from framework.database._conversation_parts_mixin import _ConversationPartsMixin, _fence_root_turn
from framework.database._conversation_search_mixin import _ConversationSearchMixin
from framework.database._conversation_timeline_mixin import _ConversationTimelineMixin
from framework.database._grants_mixin import _GrantsMixin
from framework.database._postgresql_helpers import (
    _attachment_link_conflicts as _attachment_link_conflicts,
    _escape_like_pattern as _escape_like_pattern,
    _validate_agent_name as _validate_agent_name,
    _validate_optional_scope_filter as _validate_optional_scope_filter,
    _validate_positive_query_limit as _validate_positive_query_limit,
)
from framework.database._wiki_mixin import _WikiMixin
from framework.database.agent_mapping import agent_model_to_config
from framework.database.asyncpg_dialect import pooled_asyncpg_url
from framework.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_ATTENTION_PRIORITIES,
    CONVERSATION_ATTENTION_STATUSES,
    CONVERSATION_GRANT_ACCESS_LEVELS,
    CONVERSATION_GRANT_ACCESS_ORDER,
    CONVERSATION_OWNER_GRANT_SOURCE,
    CONVERSATION_PART_STATUSES,
    CONVERSATION_RUN_TERMINAL_STATUSES,
    CONVERSATION_TENANT_GRANTEE_ID,
    CORE_MEMORY_SCOPE_MAX_CHARS,
    HNSW_EF_SEARCH,
    HNSW_EF_SEARCH_MAX,
    SHORTHAND_MEMORY_PREFIX,
    SYSTEM_EVENT_PART_TYPE,
    ApprovalArtifactPersistenceProjection,
    ArtifactCatalogChangedError,
    ArtifactContentConflict,
    ArtifactData,
    ArtifactDraftData,
    ArtifactPersistenceProjection,
    ArtifactReviewMarkerProjection,
    ArtifactReviewMarkerProjector,
    AttachmentData,
    ConversationContextRefData,
    ConversationData,
    ConversationGrantData,
    ConversationInboxCountsData,
    ConversationMarkerData,
    ConversationRunData,
    DatabaseConfig,
    ExecutionMetricData,
    GoalBackgroundTurnCountsData,
    MemoryBudgetExceeded,
    MemoryContentConflict,
    MemoryCreateResult,
    MemoryData,
    MemoryMutationData,
    PromptBlockData,
    PromptBlockReferenced,
    PromptConfigData,
    PromptRevisionConflict,
    ShorthandMemoryError,
    UserSettingsData,
    asyncpg_pgbouncer_connect_args,
    dedupe_conversation_context_refs,
    is_user_visible_part,
    memory_prompt_length,
    shorthand_terms,
    validate_conversation_grant_source,
    validate_conversation_grant_values,
    validate_conversation_origin_type_filter,
    with_pgbouncer_dialect_args,
)
from framework.database.connection_metrics import install_connection_metrics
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
    ConversationTopicAssignment,
    ConversationUserState,
    ExecutionMetric,
    GoalRun,
    Memory,
    PromptBlock,
    PromptConfig,
    UserSettings,
    foreground_run_filter,
    visible_root_message_part_filter,
)
from framework.exceptions import ArtifactActionEventLimitError, OptimisticLockError
from framework.goals.conversation_markers import (
    ATTENTION_REMINDERS_METADATA_KEY,
    GOAL_MARKER_SOURCE_TYPE,
)
from framework.logging.enhanced_logger import get_logger
from framework.memory.recall import (
    ARCHIVAL_RECALL_SQL,
    ARCHIVAL_SCOPE_CANDIDATES_SQL,
    ARCHIVAL_VECTOR_SQL,
    CORE_RECALL_SQL,
    ArchivalRecall,
    ArchivalRecallMatch,
    CoreRecall,
    fuse_archival_matches,
    vector_literal,
)
from framework.models.agent_models import AgentConfig
from framework.models.approval_models import ApprovalStatus
from framework.models.enums import ExecutionType
from framework.security.redaction import redact_text
from framework.services.child_notice_receipts import consume_receipts_in_session
from framework.services.prompt_block_ownership import validate_prompt_block_owners_in_session
from framework.streaming.conversation_stream_notifications import (
    notify_conversation_stream_changed,
    notify_conversation_streams_changed,
)
from framework.utils.datetime_utils import utc_now_aware, utc_now_naive
from framework.utils.db_session import session_scope

if TYPE_CHECKING:
    from framework.prompts.catalog import PromptBlockSnapshot

logger = get_logger()

# ``(scope, agent_id, kind, content, valid_until, content_embedding_model)``. A memory add reuses an existing row only
# on an exact key match; core keys carry no expiry or embedding model.
MemoryDuplicateKey = tuple[str, str | None, str, str, datetime | None, str | None]


def _memory_duplicate_key(
    scope: str,
    agent_id: str | None,
    kind: str,
    content: str,
    valid_until: datetime | None,
    embedding_model: str | None,
) -> MemoryDuplicateKey:
    if kind == "core":
        return (scope, agent_id, kind, content, None, None)
    return (scope, agent_id, kind, content, valid_until, embedding_model)


async def _fence_root_run(session: AsyncSession, run_id: str) -> None:
    # Deferred because connection.py imports this database implementation.
    from framework.services.conversation_root_turn_service import fence_current_root_run

    await fence_current_root_run(session, run_id)


def _bound_root_turn_generation(conversation_id: str) -> int | None:
    """Runs created inside a bound turn belong to its generation."""
    from framework.services.conversation_root_turn_service import current_root_turn

    lease = current_root_turn()
    if lease is None or lease.authority.conversation_id != conversation_id:
        return None
    return lease.authority.generation


_SETTINGS_MISSING: object = object()


def _log_memory_db_error(operation: str, error: SQLAlchemyError) -> None:
    logger.error(
        f"Memory {operation} failed",
        event="memory_db_error",
        data={"operation": operation, "error_type": type(error).__name__, "message": redact_text(str(error))},
    )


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


def _attachment_not_held_by_draft() -> Any:
    """A file a sub-agent saved stays out of attachment listings while its saved_file artifact is a draft."""
    return ~exists().where(
        ArtifactInstance.conversation_id == Attachment.conversation_id,
        ArtifactInstance.draft_owner_call_id.is_not(None),
        ArtifactInstance.artifact_type == "saved_file",
        ArtifactInstance.content["file_id"].as_string() == Attachment.id,
    )


class PostgreSQLDatabase(
    _AgentCatalogMixin,
    _ContentCatalogMixin,
    _ConversationPartsMixin,
    _ConversationPagesMixin,
    _ConversationSearchMixin,
    _ConversationTimelineMixin,
    _GrantsMixin,
    _WikiMixin,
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
                connect_args=asyncpg_pgbouncer_connect_args(self.config.pgbouncer_mode),
            )

            # Create session factory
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

            # Note: Tables are created by Alembic migrations, not auto-creation
            # This prevents conflicts between SQLAlchemy auto-creation and Alembic migrations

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
            logger.error(f"Failed to initialize PostgreSQL database: {e}")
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
        if key == "reflection_forced_final" and value is not None and type(value) is not bool:
            raise ValueError("Conversation part reflection_forced_final must be a bool")
        if key == "reflection_rejected_count" and value is not None and (type(value) is not int or value < 0):
            raise ValueError("Conversation part reflection_rejected_count must be a non-negative int")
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

    def _conversation_access_level_filter_clause(self, *, user_id: str, access_level: str) -> Any:
        if access_level not in CONVERSATION_GRANT_ACCESS_LEVELS:
            raise ValueError(f"Unsupported conversation access level: {access_level}")

        grant_rank = case(
            (ConversationGrant.access_level == "viewer", CONVERSATION_GRANT_ACCESS_ORDER["viewer"]),
            (ConversationGrant.access_level == "editor", CONVERSATION_GRANT_ACCESS_ORDER["editor"]),
            (ConversationGrant.access_level == "owner", CONVERSATION_GRANT_ACCESS_ORDER["owner"]),
            else_=-1,
        )
        highest_grant_rank = (
            select(func.max(grant_rank))
            .where(
                ConversationGrant.conversation_id == Conversation.id,
                ConversationGrant.revoked_at.is_(None),
                or_(
                    and_(ConversationGrant.grantee_type == "user", ConversationGrant.grantee_id == user_id),
                    and_(
                        ConversationGrant.grantee_type == "tenant",
                        ConversationGrant.grantee_id == CONVERSATION_TENANT_GRANTEE_ID,
                    ),
                ),
            )
            .correlate(Conversation)
            .scalar_subquery()
        )
        return highest_grant_rank == CONVERSATION_GRANT_ACCESS_ORDER[access_level]

    def _conversation_unread_filter_clause(self, *, user_id: str, unread: bool) -> Any:
        last_read_at = (
            select(ConversationUserState.last_read_at)
            .where(
                ConversationUserState.conversation_id == Conversation.id,
                ConversationUserState.user_id == user_id,
            )
            .correlate(Conversation)
            .scalar_subquery()
        )
        is_unread = and_(
            or_(
                last_read_at.is_(None),
                and_(
                    Conversation.last_message_at.is_not(None),
                    last_read_at < Conversation.last_message_at,
                ),
                and_(
                    Conversation.last_message_at.is_(None),
                    # Legacy/system conversations can lack last_message_at; updated_at keeps unread badges aligned
                    # with the sidebar ordering timestamp instead of hiding those rows from unread counts.
                    last_read_at < Conversation.updated_at,
                ),
            )
        )
        return is_unread if unread else ~is_unread

    def _conversation_list_filters(
        self,
        *,
        user_id: str | None = None,
        owner_user_id: str | None = None,
        owner_user_ids: Sequence[str] | None = None,
        agent_id: str | None = None,
        feedback: str | None = None,
        topic_id: str | None = None,
        created_from: date | None = None,
        created_before: date | None = None,
        origin_type: str | None = None,
        metadata_key: str | None = None,
        metadata_contains: dict[str, Any] | None = None,
        context_ref_filter: dict[str, str] | None = None,
        exclude_origin_type: str | None = None,
        attention_status: str | None = None,
        attention_user_id: str | None = None,
        access_level: str | None = None,
        unread: bool | None = None,
        viewer_user_id: str | None = None,
        scope_partition_key: str | None = None,
        conversation_id: str | None = None,
        scope_partition_keys: tuple[str, ...] | None = None,
    ) -> list[Any]:
        """Shared filters for list/count conversation queries.

        Evaluation conversations stay out of every list unless the query names them: by the evaluation owner (the
        evals route) or by exact conversation id (the running turn searching its own conversation).
        """
        filters: list[Any] = [Conversation.is_active]
        if created_from is not None:
            filters.append(Conversation.created_at >= created_from)
        if created_before is not None:
            filters.append(Conversation.created_at < created_before)
        if conversation_id is not None:
            filters.append(Conversation.id == conversation_id)
        elif owner_user_id != EVALUATION_SERVICE_IDENTITY.user_id:
            filters.append(Conversation.owner_user_id.is_distinct_from(EVALUATION_SERVICE_IDENTITY.user_id))
        if scope_partition_key is not None:
            filters.append(Conversation.scope_partition_key == scope_partition_key)
        if scope_partition_keys is not None:
            filters.append(Conversation.scope_partition_key.in_(scope_partition_keys))
        included_origin_types = validate_conversation_origin_type_filter(origin_type)
        excluded_origin_types = validate_conversation_origin_type_filter(
            exclude_origin_type,
            field_name="exclude_origin_type",
        )
        resolved_viewer_user_id = viewer_user_id or user_id
        if (
            attention_user_id is not None
            and resolved_viewer_user_id is not None
            and attention_user_id != resolved_viewer_user_id
        ):
            raise ValueError("conversation filters require attention_user_id and viewer_user_id to match")

        if user_id:
            filters.append(self._conversation_grant_exists(user_id=user_id, required_access_level="viewer"))

        if owner_user_id is not None:
            filters.append(Conversation.owner_user_id == owner_user_id)
        if owner_user_ids is not None:
            filters.append(Conversation.owner_user_id.in_(owner_user_ids))

        if agent_id:
            filters.append(Conversation.agent_id == agent_id)

        if topic_id is not None:
            filters.append(
                exists().where(
                    ConversationTopicAssignment.conversation_id == Conversation.id,
                    ConversationTopicAssignment.topic_id == topic_id,
                )
            )

        if feedback is not None:
            positive_feedback = exists().where(
                ConversationPart.conversation_id == Conversation.id,
                ConversationPart.part_type == AGENT_TEXT_PART_TYPE,
                *visible_root_message_part_filter(),
                ConversationPart.feedback == "thumbs_up",
            )
            negative_feedback = exists().where(
                ConversationPart.conversation_id == Conversation.id,
                ConversationPart.part_type == AGENT_TEXT_PART_TYPE,
                *visible_root_message_part_filter(),
                ConversationPart.feedback == "thumbs_down",
            )
            if feedback == "positive":
                filters.append(positive_feedback)
            elif feedback == "negative":
                filters.append(negative_feedback)
            elif feedback == "none":
                filters.append(and_(~positive_feedback, ~negative_feedback))
            else:
                raise ValueError(f"Unsupported conversation feedback filter: {feedback}")

        if len(included_origin_types) == 1:
            filters.append(Conversation.origin_type == included_origin_types[0])
        elif included_origin_types:
            filters.append(Conversation.origin_type.in_(included_origin_types))

        if metadata_key:
            filters.append(Conversation.extra_metadata.op("?")(metadata_key))

        if metadata_contains:
            filters.append(Conversation.extra_metadata.contains(metadata_contains))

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
            filters.append(Conversation.origin_type != excluded_origin_types[0])
        elif excluded_origin_types:
            filters.append(~Conversation.origin_type.in_(excluded_origin_types))

        if attention_status:
            filters.append(
                self._attention_status_filter_clause(
                    attention_status=attention_status,
                    user_id=attention_user_id,
                )
            )

        if access_level is not None:
            if resolved_viewer_user_id is None:
                raise ValueError("access_level filter requires a viewer user id")
            filters.append(
                self._conversation_access_level_filter_clause(
                    user_id=resolved_viewer_user_id,
                    access_level=access_level,
                )
            )

        if unread is not None:
            if resolved_viewer_user_id is None:
                raise ValueError("unread filter requires a viewer user id")
            filters.append(
                self._conversation_unread_filter_clause(
                    user_id=resolved_viewer_user_id,
                    unread=unread,
                )
            )

        return filters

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
                    scope_partition_key=conversation.scope_partition_key,
                    creation_scope=conversation.creation_scope.model_dump(mode="json")
                    if conversation.creation_scope is not None
                    else None,
                    created_at=conversation.created_at,
                    updated_at=conversation.updated_at,
                    is_active=conversation.is_active,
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
                await session.commit()
                return self._conversation_to_data(db_conversation)

        except SQLAlchemyError as e:
            logger.error(f"Failed to create conversation {conversation.id}: {e}")
            raise

    async def get_conversation(
        self,
        conversation_id: str,
        user_id: str | None = None,
        *,
        scope_partition_key: str | None = None,
        scope_partition_keys: tuple[str, ...] | None = None,
    ) -> ConversationData | None:
        """Get a conversation by ID."""
        try:
            async with self.async_session_factory() as session:
                db_conversation = await session.get(Conversation, conversation_id)
                if db_conversation is None:
                    return None
                conversation_scope_partition = typing_cast(Any, db_conversation).scope_partition_key
                if scope_partition_key is not None and conversation_scope_partition != scope_partition_key:
                    return None
                if scope_partition_keys is not None and conversation_scope_partition not in scope_partition_keys:
                    return None
                summary = (await self._conversation_page_summaries(session, [conversation_id])).get(conversation_id)
                if summary is None:
                    return None
                latest_status, positive, negative, has_busy = summary
                return self._conversation_to_data(
                    db_conversation,
                    has_active_generation=has_busy,
                    latest_run_status=latest_status,
                    has_positive_feedback=positive,
                    has_negative_feedback=negative,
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
        scope_partition_key: str | None = None,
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
                        (
                            Conversation.scope_partition_key.is_(None)
                            if scope_partition_key is None
                            else Conversation.scope_partition_key == scope_partition_key
                        ),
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
                await _fence_root_turn(session, conversation_id)
                db_conversation = await session.get(Conversation, conversation_id)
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
                db_conversation.updated_at = utc_now_naive()

                await session.commit()
                await notify_conversation_stream_changed(conversation_id)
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
                await _fence_root_turn(session, conversation_id)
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
                result = await session.execute(
                    stmt,
                    {
                        "delta": json.dumps(metadata_delta),
                        "updated_at": utc_now_naive(),
                        "conversation_id": conversation_id,
                    },
                )
                await session.commit()
                if (result.rowcount or 0) > 0:
                    await notify_conversation_stream_changed(conversation_id)
        except SQLAlchemyError as e:
            logger.error(f"Failed to merge conversation metadata for {conversation_id}: {e}", exc_info=True)

    async def update_agent_lab_auto_if_current(
        self,
        conversation_id: str,
        expected_auto: dict[str, Any],
        next_auto: dict[str, Any],
    ) -> ConversationData | None:
        """Replace one Lab auto state only if no concurrent request changed it."""
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(
                        """
                        UPDATE conversations
                           SET extra_metadata = jsonb_set(
                                 COALESCE(extra_metadata::jsonb, '{}'::jsonb),
                                 '{agent_lab,auto}',
                                 CAST(:next_auto AS jsonb),
                                 true
                               ),
                               updated_at = :updated_at
                         WHERE id = :conversation_id
                           AND COALESCE(
                                 NULLIF(extra_metadata::jsonb -> 'agent_lab' -> 'auto', '{}'::jsonb),
                                 '{"mode":"manual","proposals":[]}'::jsonb
                               )
                               = CAST(:expected_auto AS jsonb)
                        """
                    ),
                    {
                        "conversation_id": conversation_id,
                        "expected_auto": json.dumps(expected_auto),
                        "next_auto": json.dumps(next_auto),
                        "updated_at": utc_now_naive(),
                    },
                )
                updated = (result.rowcount or 0) > 0
                await session.commit()
            if not updated:
                return None
            await notify_conversation_stream_changed(conversation_id)
            return await self.get_conversation(conversation_id)
        except SQLAlchemyError as e:
            logger.error(f"Failed to compare-and-set Agent Lab auto state for {conversation_id}: {e}", exc_info=True)
            raise

    async def commit_agent_lab_recommendation_approval(
        self,
        *,
        session_id: str,
        owner_user_id: str,
        agent_id: str,
        child_id: str,
        child_title: str,
        child_origin_id: str,
        child_metadata: dict[str, Any],
        session_metadata: dict[str, Any],
        expected_agent_lab_metadata: dict[str, Any],
        message_id: str,
        message_responses: list[dict[str, Any]],
    ) -> tuple[ConversationData, ConversationData] | None:
        """Commit one recommendation approval and its response as one transaction.

        The parent CAS, child candidate, and seeded message update must either
        all become visible or none of them may persist. The stable child origin
        also lets a retry reuse a child created by an interrupted older attempt
        instead of creating a second candidate conversation.
        """
        now = utc_now_naive()
        async with self.async_session_factory() as session, session.begin():
            parent_result = await session.execute(
                select(Conversation).where(Conversation.id == session_id).with_for_update()
            )
            parent = parent_result.scalar_one_or_none()
            if parent is None:
                return None
            parent_metadata = dict(parent.extra_metadata)
            agent_lab_metadata = parent_metadata.get(AGENT_LAB_ORIGIN_TYPE)
            if agent_lab_metadata != expected_agent_lab_metadata:
                return None

            message_result = await session.execute(
                select(ConversationPart).where(ConversationPart.id == message_id).with_for_update()
            )
            message_part = message_result.scalar_one_or_none()
            if message_part is None or typing_cast(str, message_part.conversation_id) != session_id:
                raise ValueError("The seeded Agent Lab message is unavailable")

            scope_clause = (
                Conversation.scope_partition_key.is_(None)
                if parent.scope_partition_key is None
                else Conversation.scope_partition_key == parent.scope_partition_key
            )
            child_result = await session.execute(
                select(Conversation)
                .where(
                    Conversation.owner_user_id == owner_user_id,
                    Conversation.origin_type == AGENT_LAB_ORIGIN_TYPE,
                    Conversation.origin_id == child_origin_id,
                    scope_clause,
                )
                .limit(1)
            )
            child = child_result.scalar_one_or_none()
            if child is None:
                child = Conversation(
                    id=child_id,
                    owner_user_id=owner_user_id,
                    title=child_title,
                    agent_id=agent_id,
                    extra_metadata=child_metadata,
                    origin_type=AGENT_LAB_ORIGIN_TYPE,
                    origin_id=child_origin_id,
                    scope_partition_key=parent.scope_partition_key,
                    creation_scope=parent.creation_scope,
                    created_at=now,
                    updated_at=now,
                    is_active=True,
                )
                session.add(child)
                session.add(
                    ConversationGrant(
                        id=self._grant_id(child.id, "user", owner_user_id),
                        conversation_id=child.id,
                        grantee_type="user",
                        grantee_id=owner_user_id,
                        access_level="owner",
                        grant_source=CONVERSATION_OWNER_GRANT_SOURCE,
                        granted_by_user_id=owner_user_id,
                        created_at=now,
                        updated_at=now,
                    )
                )
            elif (
                typing_cast(str, child.id) != child_id
                or typing_cast(str, child.agent_id) != agent_id
                or typing_cast(str, child.owner_user_id) != owner_user_id
            ):
                raise ValueError("Agent Lab approval origin belongs to a different candidate conversation")

            next_agent_lab_metadata = session_metadata.get(AGENT_LAB_ORIGIN_TYPE)
            if not isinstance(next_agent_lab_metadata, dict):
                raise ValueError("Agent Lab approval metadata is unavailable")
            parent_metadata[AGENT_LAB_ORIGIN_TYPE] = next_agent_lab_metadata
            parent.extra_metadata = parent_metadata
            parent.updated_at = now
            message_metadata = dict(message_part.extra_metadata)
            message_metadata["responses"] = message_responses
            message_part.extra_metadata = message_metadata
            message_part.completed_at = now

        await notify_conversation_stream_changed(session_id)
        await notify_conversation_stream_changed(child.id)
        parent_data = await self.get_conversation(session_id)
        child_data = await self.get_conversation(child.id)
        if parent_data is None or child_data is None:
            raise RuntimeError("Agent Lab approval committed but its conversation could not be reloaded")
        return parent_data, child_data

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
                from framework.services.response_write_fences import require_non_replay_writer

                require_non_replay_writer()
                await _fence_root_turn(session, conversation_id)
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
                            CAST(:expected_updated_at AS text) IS NULL
                            AND COALESCE(
                                jsonb_typeof(
                                    COALESCE(extra_metadata::jsonb, '{}'::jsonb) -> 'llm_memory_checkpoint'
                                ),
                                'null'
                            ) = 'null'
                        )
                        OR (
                            CAST(:expected_updated_at AS text) IS NOT NULL
                            AND COALESCE(
                                extra_metadata::jsonb -> 'llm_memory_checkpoint' ->> 'updated_at', ''
                            ) = CAST(:expected_updated_at AS text)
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
                if row is not None:
                    await notify_conversation_stream_changed(conversation_id)
                return row is not None
        except SQLAlchemyError as e:
            logger.error(f"Failed CAS update for memory checkpoint conversation_id={conversation_id}: {e}")
            raise

    async def compare_and_set_root_memory_checkpoint_source(
        self,
        *,
        conversation_id: str,
        checkpoint: dict[str, Any],
        expected_checkpoint: dict[str, Any] | None,
        issuer: dict[str, Any],
        scope_partition_key: str | None,
        covered_prefix: list[dict[str, Any]],
        summary_material: dict[str, Any],
        compacted_count: int,
        parent_call_id: str | None,
        root_call_id: str | None,
        trigger_reason: str | None,
    ) -> str:
        """Atomically commit a source-verified root checkpoint and its events."""
        from framework.agents.history_rebuilder import rebuild_in_session
        from framework.agents.hydration_retention import evict_stale_tool_results
        from framework.agents.message_seq import strip_seq_keys
        from framework.citations.egress import expand_owned_citation_messages
        from framework.services.conversation_root_turn_service import RootTurnAuthorityLost
        from framework.services.conversation_service import ConversationService
        from framework.services.response_write_fences import guard_root_memory_checkpoint_source_in_session
        from framework.services.system_events import SystemEventKind, build_system_event

        if parent_call_id is not None or compacted_count < 0:
            return "source_unverifiable"
        if summary_material.get("messages") is None or not isinstance(summary_material.get("formatted_messages"), list):
            return "source_unverifiable"
        if root_call_id is None:
            return "source_unverifiable"

        try:
            async with self.async_session_factory() as session:
                await session.begin()
                parsed_issuer = await guard_root_memory_checkpoint_source_in_session(
                    session, issuer, scope_partition_key=scope_partition_key
                )
                if (
                    parsed_issuer.conversation_id != conversation_id
                    or parsed_issuer.response_root_call_id != root_call_id
                ):
                    return "source_unverifiable"

                conversation_metadata = await session.scalar(
                    text("SELECT extra_metadata FROM conversations WHERE id = :conversation_id FOR UPDATE"),
                    {"conversation_id": conversation_id},
                )
                if not isinstance(conversation_metadata, dict):
                    return "source_unverifiable"
                previous = conversation_metadata.get("llm_memory_checkpoint")
                if not json_values_equal(previous, expected_checkpoint):
                    return "checkpoint_compare_lost"

                covered_until_seq = checkpoint.get("covered_until_seq")
                if type(covered_until_seq) is not int:
                    return "source_unverifiable"
                from framework.agents.conversation_memory import (
                    ConversationMemoryManager,
                    MemoryCheckpoint,
                    conversation_summary_message,
                )

                memory_manager = ConversationMemoryManager()
                checkpoint_window = bool(
                    covered_prefix
                    and covered_prefix[0].get("_seq") is None
                    and memory_manager._is_conversation_summary_message(covered_prefix[0])
                )
                min_seq = None
                if checkpoint_window:
                    if not isinstance(previous, dict):
                        return "source_unverifiable"
                    min_seq = previous["covered_until_seq"]
                current_history = await rebuild_in_session(conversation_id, session, min_seq=min_seq)
                if checkpoint_window and isinstance(previous, dict):
                    previous_checkpoint = MemoryCheckpoint.model_validate(previous)
                    current_history.insert(
                        0,
                        conversation_summary_message(
                            previous_checkpoint.summary_text, previous_checkpoint.summarized_images
                        ),
                    )
                evict_stale_tool_results(current_history)
                _, current_body = memory_manager._split_body_messages(current_history)
                actual_prefix = current_body[: len(covered_prefix)]
                if (
                    not actual_prefix
                    or actual_prefix[-1].get("_seq") != covered_until_seq
                    or self._checkpoint_source_json(strip_seq_keys(actual_prefix))
                    != self._checkpoint_source_json(strip_seq_keys(covered_prefix))
                ):
                    return "source_unverifiable"

                source_messages = summary_material["messages"]
                if not isinstance(source_messages, list):
                    return "source_unverifiable"
                if not all(isinstance(message, dict) for message in source_messages):
                    return "source_unverifiable"
                expanded_prefix = await expand_owned_citation_messages(
                    actual_prefix, surface="history_compaction", session=session
                )
                candidates: list[dict[str, Any]] = []
                cursor = 0
                for message in source_messages:
                    # Private seq/provenance keys are not part of the summarizer's input.
                    expected = self._checkpoint_source_json(strip_seq_keys([message]))
                    index = next(
                        (
                            index
                            for index in range(cursor, len(expanded_prefix))
                            if self._checkpoint_source_json(strip_seq_keys([expanded_prefix[index]])) == expected
                        ),
                        None,
                    )
                    if index is None:
                        return "source_unverifiable"
                    candidates.append(expanded_prefix[index])
                    cursor = index + 1
                formatted = [
                    line
                    for turn in memory_manager._complete_turns(candidates)
                    for line in memory_manager._format_messages(turn)
                ]
                if formatted != summary_material["formatted_messages"]:
                    return "source_unverifiable"

                prior_covered_seq = previous.get("covered_until_seq", -1) if isinstance(previous, dict) else -1
                events: list[dict[str, Any]] = []
                if covered_until_seq > prior_covered_seq:
                    hidden = build_system_event(
                        kind=SystemEventKind.HISTORY_COMPACTION_CONTEXT,
                        trigger_display="History summarized",
                        body="History summary checkpoint recorded.",
                        metadata={
                            "covered_until_seq": covered_until_seq,
                            "compacted_count": compacted_count,
                            "summary_storage": "conversation.metadata.llm_memory_checkpoint.summary_text",
                        },
                    )
                    events.append(
                        {
                            "part_id": f"ctx_compaction_{conversation_id}_{covered_until_seq}",
                            "content": hidden.content,
                            "extra_metadata": hidden.extra_metadata,
                            "parent_call_id": None,
                            "root_call_id": None,
                        }
                    )
                if compacted_count > 0:
                    visible_metadata: dict[str, Any] = {
                        "compacted_count": compacted_count,
                        "covered_until_seq": covered_until_seq,
                    }
                    summary_text = checkpoint.get("summary_text")
                    if isinstance(summary_text, str) and summary_text.strip():
                        visible_metadata["summary_text"] = summary_text.strip()
                    if trigger_reason:
                        visible_metadata["trigger_reason"] = trigger_reason
                    visible = build_system_event(
                        kind=SystemEventKind.HISTORY_COMPACTION_VISIBLE,
                        trigger_display=f"Compacted {compacted_count} earlier messages into a summary",
                        body=(
                            f"A history summary checkpoint was created here covering the preceding "
                            f"{compacted_count} messages."
                        ),
                        metadata=visible_metadata,
                    )
                    scope = parent_call_id or "root"
                    events.append(
                        {
                            "part_id": f"ctx_compaction_visible_{conversation_id}_{scope}_{covered_until_seq}",
                            "content": visible.content,
                            "extra_metadata": visible.extra_metadata,
                            "parent_call_id": parent_call_id,
                            "root_call_id": root_call_id,
                        }
                    )

                result = await session.execute(
                    text("""
                    UPDATE conversations
                    SET extra_metadata = jsonb_set(
                        COALESCE(extra_metadata::jsonb, '{}'::jsonb),
                        '{llm_memory_checkpoint}',
                        CAST(:checkpoint_json AS jsonb),
                        true
                    )::jsonb,
                    updated_at = :updated_at
                    WHERE id = :conversation_id
                    RETURNING id
                    """),
                    {
                        "conversation_id": conversation_id,
                        "checkpoint_json": json.dumps(checkpoint),
                        "updated_at": utc_now_naive(),
                    },
                )
                if result.first() is None:
                    return "checkpoint_compare_lost"

                existing_parts: dict[str, Any] = {}
                new_events: list[dict[str, Any]] = []
                for event in events:
                    existing = await session.get(ConversationPart, event["part_id"])
                    if existing is None:
                        new_events.append(event)
                    else:
                        if (
                            typing_cast(str, existing.conversation_id) != conversation_id
                            or typing_cast(str, existing.part_type) != SYSTEM_EVENT_PART_TYPE
                        ):
                            raise ValueError("Deterministic compaction event ID belongs to another part")
                        existing_parts[event["part_id"]] = event

                start_seq = None
                if new_events:
                    block_size = len(new_events)
                    reserved = await session.execute(
                        text("""
                        UPDATE conversations
                        SET next_conversation_part_seq = GREATEST(
                            next_conversation_part_seq,
                            (SELECT COALESCE(MAX(seq), -1) + 1 FROM conversation_parts
                             WHERE conversation_id = :conversation_id)
                        ) + :block_size
                        WHERE id = :conversation_id
                        RETURNING next_conversation_part_seq - :block_size AS start_seq
                        """),
                        {"conversation_id": conversation_id, "block_size": block_size},
                    )
                    start_seq = int(reserved.scalar_one())

                for event in existing_parts.values():
                    existing = await session.get(ConversationPart, event["part_id"], with_for_update=True)
                    if existing is None:
                        raise RuntimeError("Existing compaction event disappeared during checkpoint write")
                    self._apply_part_updates(
                        existing,
                        {
                            "content": event["content"],
                            "extra_metadata": event["extra_metadata"],
                            "completed_at": utc_now_naive(),
                            "replaced_at": None,
                            "parent_call_id": event["parent_call_id"],
                            "root_call_id": event["root_call_id"],
                        },
                    )
                    # Match the canonical system-event upsert's visible activity bookkeeping.
                    await session.execute(
                        text("""
                        UPDATE conversations
                        SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now),
                            last_message_at = CASE WHEN :is_visible
                                THEN GREATEST(COALESCE(last_message_at, 'epoch'::timestamp), :now)
                                ELSE last_message_at END,
                            replay_version = replay_version + 1,
                            structural_version = structural_version + 1
                        WHERE id = :conversation_id
                        """),
                        {
                            "now": utc_now_naive(),
                            "is_visible": is_user_visible_part(
                                part_type=existing.part_type,
                                parent_call_id=existing.parent_call_id,
                                extra_metadata=existing.extra_metadata,
                            ),
                            "conversation_id": conversation_id,
                        },
                    )

                for offset, event in enumerate(new_events):
                    part = ConversationService._system_event_part_data(
                        conversation_id=conversation_id,
                        content=event["content"],
                        part_id=event["part_id"],
                        extra_metadata=event["extra_metadata"],
                        parent_call_id=event["parent_call_id"],
                        root_call_id=event["root_call_id"],
                        seq=typing_cast(int, start_seq) + offset,
                    )
                    await self._insert_conversation_part_in_session(session, part, commit=False)

                await session.commit()
            await notify_conversation_stream_changed(conversation_id)
            return "checkpoint_written"
        except SQLAlchemyError as e:
            logger.error(f"Failed source-bound memory checkpoint conversation_id={conversation_id}: {e}")
            raise
        except RootTurnAuthorityLost:
            return "source_unverifiable"

    @staticmethod
    def _checkpoint_source_json(value: Any) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)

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
                from framework.services.response_write_fences import require_non_replay_writer

                require_non_replay_writer()
                await _fence_root_turn(session, conversation_id)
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
                            CAST(:expected_updated_at AS text) IS NULL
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
                            CAST(:expected_updated_at AS text) IS NOT NULL
                            AND COALESCE(
                                extra_metadata::jsonb
                                    -> 'llm_scoped_memory_checkpoints'
                                    -> CAST(:scope_key AS text)
                                    ->> 'updated_at',
                                ''
                            ) = CAST(:expected_updated_at AS text)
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
                if row is not None:
                    await notify_conversation_stream_changed(conversation_id)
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
        metadata_key: str | None = None,
        metadata_contains: dict[str, Any] | None = None,
        context_ref_filter: dict[str, str] | None = None,
        exclude_origin_type: str | None = None,
        attention_status: str | None = None,
        attention_user_id: str | None = None,
        access_level: str | None = None,
        unread: bool | None = None,
        viewer_user_id: str | None = None,
        owner_user_id: str | None = None,
        owner_user_ids: Sequence[str] | None = None,
        feedback: str | None = None,
        topic_id: str | None = None,
        created_from: date | None = None,
        created_before: date | None = None,
        scope_partition_key: str | None = None,
        scope_partition_keys: tuple[str, ...] | None = None,
        session: AsyncSession | None = None,
    ) -> list[ConversationData]:
        """List conversations with pagination, optionally filtered by grant-visible user."""
        try:
            async with session_scope(self, session) as scoped_session:
                stmt = select(Conversation).where(
                    *self._conversation_list_filters(
                        user_id=user_id,
                        owner_user_id=owner_user_id,
                        owner_user_ids=owner_user_ids,
                        agent_id=agent_id,
                        feedback=feedback,
                        topic_id=topic_id,
                        created_from=created_from,
                        created_before=created_before,
                        origin_type=origin_type,
                        metadata_key=metadata_key,
                        metadata_contains=metadata_contains,
                        context_ref_filter=context_ref_filter,
                        exclude_origin_type=exclude_origin_type,
                        attention_status=attention_status,
                        attention_user_id=attention_user_id,
                        access_level=access_level,
                        unread=unread,
                        viewer_user_id=viewer_user_id,
                        scope_partition_key=scope_partition_key,
                        scope_partition_keys=scope_partition_keys,
                    )
                )

                stmt = stmt.order_by(desc(Conversation.updated_at), desc(Conversation.id)).limit(limit).offset(offset)
                result = await scoped_session.execute(stmt)
                conversations = result.scalars().all()

                return await self._list_conversation_data_with_run_flags(
                    scoped_session,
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
        metadata_key: str | None = None,
        metadata_contains: dict[str, Any] | None = None,
        context_ref_filter: dict[str, str] | None = None,
        exclude_origin_type: str | None = None,
        attention_status: str | None = None,
        attention_user_id: str | None = None,
        access_level: str | None = None,
        unread: bool | None = None,
        viewer_user_id: str | None = None,
        owner_user_id: str | None = None,
        owner_user_ids: Sequence[str] | None = None,
        feedback: str | None = None,
        topic_id: str | None = None,
        created_from: date | None = None,
        created_before: date | None = None,
        scope_partition_key: str | None = None,
        scope_partition_keys: tuple[str, ...] | None = None,
        session: AsyncSession | None = None,
    ) -> int:
        """Count conversations matching list_conversations filters."""
        try:
            async with session_scope(self, session) as scoped_session:
                stmt = (
                    select(func.count())
                    .select_from(Conversation)
                    .where(
                        *self._conversation_list_filters(
                            user_id=user_id,
                            owner_user_id=owner_user_id,
                            owner_user_ids=owner_user_ids,
                            agent_id=agent_id,
                            feedback=feedback,
                            topic_id=topic_id,
                            created_from=created_from,
                            created_before=created_before,
                            origin_type=origin_type,
                            metadata_key=metadata_key,
                            metadata_contains=metadata_contains,
                            context_ref_filter=context_ref_filter,
                            exclude_origin_type=exclude_origin_type,
                            attention_status=attention_status,
                            attention_user_id=attention_user_id,
                            access_level=access_level,
                            unread=unread,
                            viewer_user_id=viewer_user_id,
                            scope_partition_key=scope_partition_key,
                            scope_partition_keys=scope_partition_keys,
                        )
                    )
                )
                return int((await scoped_session.scalar(stmt)) or 0)
        except SQLAlchemyError as e:
            logger.error(
                "Failed to count conversations",
                event="conversation.count.failed",
                data={
                    "user_id": user_id,
                    "agent_id": agent_id,
                    "origin_type": origin_type,
                    "context_ref_filter": context_ref_filter,
                    "exclude_origin_type": exclude_origin_type,
                    "attention_status": attention_status,
                    "attention_user_id": attention_user_id,
                    "access_level": access_level,
                    "unread": unread,
                    "viewer_user_id": viewer_user_id,
                    "error": str(e),
                },
            )
            raise

    async def count_conversation_inbox(
        self,
        user_id: str | None = None,
        agent_id: str | None = None,
        origin_type: str | None = None,
        context_ref_filter: dict[str, str] | None = None,
        exclude_origin_type: str | None = None,
        attention_user_id: str | None = None,
        access_level: str | None = None,
        unread: bool | None = None,
        viewer_user_id: str | None = None,
        allow_tenant_scope: bool = False,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> ConversationInboxCountsData:
        """Count every inbox badge bucket for a user-scoped or explicit tenant-scoped snapshot."""
        if user_id is None and not allow_tenant_scope:
            raise ValueError("count_conversation_inbox requires user_id unless tenant scope is explicit")
        if viewer_user_id is None:
            raise ValueError("conversation inbox counts require a viewer user id")
        if attention_user_id is not None and attention_user_id != viewer_user_id:
            raise ValueError("conversation inbox counts require attention_user_id and viewer_user_id to match")
        async with session_scope(self, session) as scoped_session:
            base_filters = self._conversation_list_filters(
                user_id=user_id,
                agent_id=agent_id,
                origin_type=origin_type,
                context_ref_filter=context_ref_filter,
                exclude_origin_type=exclude_origin_type,
                attention_user_id=attention_user_id,
                access_level=None,
                unread=None,
                viewer_user_id=viewer_user_id,
                scope_partition_key=scope_partition_key,
            )
            if access_level is not None:
                base_filters.append(
                    self._conversation_access_level_filter_clause(
                        user_id=viewer_user_id,
                        access_level=access_level,
                    )
                )
            if unread is not None:
                base_filters.append(self._conversation_unread_filter_clause(user_id=viewer_user_id, unread=unread))
            unread_clause = self._conversation_unread_filter_clause(user_id=viewer_user_id, unread=True)
            read_clause = self._conversation_unread_filter_clause(user_id=viewer_user_id, unread=False)
            # One SQL statement returns one conditional aggregate row; no badge bucket runs a separate query.
            # A conversation can count in multiple buckets in the same snapshot, e.g. unread and needs_approval.
            needs_approval_clause = self._attention_status_filter_clause(
                attention_status="needs_approval",
                user_id=attention_user_id,
            )
            needs_reply_clause = self._attention_status_filter_clause(
                attention_status="needs_reply",
                user_id=attention_user_id,
            )
            needs_review_clause = self._attention_status_filter_clause(
                attention_status="needs_review",
                user_id=attention_user_id,
            )
            stmt = (
                select(
                    func.count().label("all_count"),
                    func.count().filter(read_clause).label("read_count"),
                    func.count().filter(unread_clause).label("unread_count"),
                    func.count().filter(needs_approval_clause).label("needs_approval_count"),
                    func.count().filter(needs_reply_clause).label("needs_reply_count"),
                    func.count().filter(needs_review_clause).label("needs_review_count"),
                )
                .select_from(Conversation)
                .where(*base_filters)
            )

            try:
                result = await scoped_session.execute(stmt)
                row = result.mappings().one_or_none()
                if row is None:
                    raise InvalidRequestError("conversation inbox count query returned no row")
            except SQLAlchemyError as e:
                logger.error(
                    "Failed to count conversation inbox",
                    event="conversation.count_inbox.failed",
                    data={
                        "user_id": user_id,
                        "agent_id": agent_id,
                        "origin_type": origin_type,
                        "context_ref_filter": context_ref_filter,
                        "exclude_origin_type": exclude_origin_type,
                        "attention_user_id": attention_user_id,
                        "access_level": access_level,
                        "viewer_user_id": viewer_user_id,
                        "error": str(e),
                    },
                )
                raise

            return {
                "all": int(row["all_count"] or 0),
                "read": int(row["read_count"] or 0),
                "unread": int(row["unread_count"] or 0),
                "needs_approval": int(row["needs_approval_count"] or 0),
                "needs_reply": int(row["needs_reply_count"] or 0),
                "needs_review": int(row["needs_review_count"] or 0),
            }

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
                await notify_conversation_stream_changed(conversation_id)
                return True

        except SQLAlchemyError as e:
            logger.error(f"Failed to delete conversation {conversation_id}: {e}")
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

                await session.commit()
                return [self._conversation_context_ref_to_data(db_ref) for db_ref in persisted_refs]
        except SQLAlchemyError as e:
            logger.error(f"Failed to replace conversation context refs for {conversation_id}: {e}")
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

        async def _reserve(active_session: AsyncSession, *, commit: bool) -> int:
            start_seq = await self._reserve_conversation_part_seq_block_in_session(
                active_session,
                conversation_id=conversation_id,
                block_size=block_size,
            )
            if commit:
                await active_session.commit()
            return start_seq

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
    async def create_conversation_run(
        self,
        run: ConversationRunData,
        *,
        session: AsyncSession | None = None,
    ) -> ConversationRunData:
        """Create a durable root execution lifecycle row.

        A caller-supplied session owns the commit, and with it the stream wake.
        """
        from framework.services.response_write_fences import fence_run_admission_in_session

        if session is not None:
            await fence_run_admission_in_session(session, run.conversation_id)
            db_run = self._conversation_run_row(run)
            session.add(db_run)
            await session.flush()
            return self._conversation_run_to_data(db_run)
        try:
            async with self.async_session_factory() as session:
                await fence_run_admission_in_session(session, run.conversation_id)
                db_run = self._conversation_run_row(run)
                session.add(db_run)
                await session.commit()
                await notify_conversation_stream_changed(run.conversation_id)
                return self._conversation_run_to_data(db_run)
        except SQLAlchemyError as e:
            logger.error(f"Failed to create conversation run {run.id}: {e}")
            raise

    @staticmethod
    def _conversation_run_row(run: ConversationRunData) -> ConversationRun:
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
            root_turn_generation=_bound_root_turn_generation(run.conversation_id),
        )

    async def get_conversation_run(self, run_id: str) -> ConversationRunData | None:
        """Get a conversation run by ID."""
        try:
            async with self.async_session_factory() as session:
                db_run = await session.get(ConversationRun, run_id)
                return self._conversation_run_to_data(db_run) if db_run else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get conversation run {run_id}: {e}")
            raise

    async def has_active_foreground_conversation_run(self, conversation_id: str) -> bool:
        """Whether a human-requested root run is admitted for this conversation."""
        async with self.async_session_factory() as session:
            return bool(
                await session.scalar(
                    select(exists().where(ConversationRun.conversation_id == conversation_id, foreground_run_filter()))
                )
            )

    async def refresh_conversation_run_activity(self, run_id: str) -> ConversationRunData | None:
        """Refresh only an in-flight run; terminal rows are immutable."""
        now = utc_now_naive()
        async with self.async_session_factory() as session:
            result = await session.execute(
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
                await session.rollback()
                return None
            await session.commit()
            db_run = await session.get(ConversationRun, run_id)
        await notify_conversation_stream_changed(str(row.conversation_id))
        return self._conversation_run_to_data(db_run) if db_run else None

    async def finalize_conversation_run_if_open(
        self,
        run_id: str,
        *,
        status: str,
        error_info: dict[str, Any] | None,
        consume_receipt_seqs: frozenset[int] = frozenset(),
    ) -> ConversationRunData | None:
        """Apply the first terminal outcome and reject every delayed finalizer.

        ``consume_receipt_seqs`` commit with the outcome: a finalization that does not land consumes none.
        """
        if status not in CONVERSATION_RUN_TERMINAL_STATUSES:
            raise ValueError(f"Conversation run final status must be terminal: {status!r}")
        now = utc_now_naive()
        async with self.async_session_factory() as session:
            await _fence_root_run(session, run_id)
            from framework.services.response_write_fences import seal_root_writer_in_session

            status, error_info = await seal_root_writer_in_session(
                session, run_id, outcome=status, error_info=error_info
            )
            result = await session.execute(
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
            if row is None:
                await session.rollback()
                return None
            await consume_receipts_in_session(
                session,
                conversation_id=str(row.conversation_id),
                seqs=consume_receipt_seqs if status == "completed" else frozenset(),
            )
            await session.commit()
            db_run = await session.get(ConversationRun, run_id)
        await notify_conversation_stream_changed(str(row.conversation_id))
        return self._conversation_run_to_data(db_run) if db_run else None

    async def fail_orphaned_conversation_run(
        self,
        run_id: str,
        *,
        expected_status: str,
        expected_updated_at: datetime,
        stale_before: datetime,
        error_info: dict[str, Any],
    ) -> ConversationRunData | None:
        """Fail an in-flight run that no live root-turn owner can still settle.

        A bound run is orphaned once its lease generation was superseded or its
        owner expired; a cleanly released owner has already settled its runs. A
        run without a live owner is also orphaned once the exact revision read
        by the caller stopped heartbeating before ``stale_before``.
        """
        now = utc_now_naive()
        async with self.async_session_factory() as session:
            result = await session.execute(
                text(
                    """
                    UPDATE conversation_runs AS run
                    SET status = 'failed',
                        error_info = CAST(:error_info AS jsonb),
                        extra_metadata = COALESCE(run.extra_metadata, '{}'::jsonb)
                            || '{"orphan_recovered": true}'::jsonb,
                        completed_at = :now,
                        updated_at = :now
                    WHERE run.id = :run_id
                      AND run.status IN ('queued', 'running')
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
                    """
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
                await session.rollback()
                return None
            await session.commit()
            db_run = await session.get(ConversationRun, run_id)
        await notify_conversation_stream_changed(str(row.conversation_id))
        return self._conversation_run_to_data(db_run) if db_run else None

    async def fail_orphaned_conversation_runs(
        self,
        *,
        stale_before: datetime,
        error_info: dict[str, Any],
        limit: int,
    ) -> list[str]:
        """Fail every orphaned in-flight run whose last liveness stamp predates *stale_before*.

        Same orphan predicate as ``fail_orphaned_conversation_run``'s heartbeat
        branch: the run stopped stamping and no live root-turn owner holds its
        generation. One statement regardless of how many rows match, so sweep
        cost stays flat as run volume grows. Returns the distinct conversation
        ids that changed so the caller can wake their streams; that list is
        empty on a healthy deployment, which is the normal case.
        """
        async with self.async_session_factory() as session:
            result = await session.execute(
                text(
                    """
                    UPDATE conversation_runs AS run
                    SET status = 'failed',
                        error_info = CAST(:error_info AS jsonb),
                        extra_metadata = COALESCE(run.extra_metadata, '{}'::jsonb)
                            || '{"orphan_recovered": true}'::jsonb,
                        completed_at = :now,
                        updated_at = :now
                    WHERE run.id IN (
                        SELECT candidate.id
                        FROM conversation_runs AS candidate
                        WHERE candidate.status IN ('queued', 'running')
                          AND candidate.updated_at < :stale_before
                          AND NOT EXISTS (
                              SELECT 1 FROM conversation_root_turn_leases lease
                              WHERE lease.conversation_id = candidate.conversation_id
                                AND lease.generation = candidate.root_turn_generation
                                AND lease.owner_id IS NOT NULL
                                AND lease.expires_at > clock_timestamp()
                          )
                        ORDER BY candidate.updated_at
                        LIMIT :limit
                        FOR UPDATE OF candidate SKIP LOCKED
                    )
                    RETURNING run.conversation_id
                    """
                ),
                {
                    "stale_before": stale_before,
                    "now": utc_now_naive(),
                    "error_info": json.dumps(error_info),
                    "limit": limit,
                },
            )
            rows = result.fetchall()
            if not rows:
                await session.rollback()
                return []
            await session.commit()
        return list(dict.fromkeys(str(row.conversation_id) for row in rows))

    async def update_conversation_run_guardrail_evaluation_if_status(
        self,
        run_id: str,
        *,
        expected_status: str | None,
        evaluation_updates: dict[str, Any],
    ) -> ConversationRunData | None:
        """Merge guardrail evaluation fields only when its current status matches.

        The row lock makes stale settlement recovery a compare-and-set against
        the same durable row updated by the live guardrail worker. Whichever
        transition commits second observes the first instead of clobbering it.
        """
        try:
            async with self.async_session_factory() as session, session.begin():
                await _fence_root_run(session, run_id)
                result = await session.execute(
                    select(ConversationRun).where(ConversationRun.id == run_id).with_for_update()
                )
                db_run = result.scalar_one_or_none()
                if db_run is None:
                    return None

                metadata = dict(typing_cast(dict[str, Any], db_run.extra_metadata))
                existing_guardrails = metadata.get("guardrails")
                guardrails = dict(existing_guardrails) if isinstance(existing_guardrails, dict) else {}
                existing_evaluation = guardrails.get("evaluation")
                evaluation = dict(existing_evaluation) if isinstance(existing_evaluation, dict) else {}
                if evaluation.get("status") != expected_status:
                    return None

                evaluation.update(evaluation_updates)
                guardrails["evaluation"] = evaluation
                metadata["guardrails"] = guardrails
                db_run.extra_metadata = typing_cast(Any, metadata)
                db_run.updated_at = typing_cast(Any, utc_now_naive())

            await notify_conversation_stream_changed(db_run.conversation_id)
            return self._conversation_run_to_data(db_run)
        except SQLAlchemyError as e:
            logger.error(f"Failed to compare-and-set guardrail evaluation for run {run_id}: {e}")
            raise

    async def record_conversation_run_guardrail_evaluation(
        self,
        run_id: str,
        evaluation_key: str,
        payload: dict[str, Any],
    ) -> None:
        """Atomically record one keyed guardrail outcome."""
        try:
            async with self.async_session_factory() as session:
                await _fence_root_run(session, run_id)
                result = await session.execute(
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
                        "updated_at": utc_now_naive(),
                    },
                )
                conversation_id = result.scalar_one_or_none()
                await session.commit()
                if conversation_id is not None:
                    await notify_conversation_stream_changed(conversation_id)
        except SQLAlchemyError as e:
            logger.error(f"Failed to record guardrail evaluation for run {run_id}: {e}")
            raise

    @staticmethod
    def _conversation_runs_query(
        conversation_id: str,
        *,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        message_id: str | None = None,
        message_ids: Sequence[str] | None = None,
        limit: int | None = 50,
        offset: int = 0,
    ) -> Select[tuple[ConversationRun]]:
        stmt = select(ConversationRun).where(ConversationRun.conversation_id == conversation_id)
        if status:
            stmt = stmt.where(ConversationRun.status == status)
        if statuses is not None:
            stmt = stmt.where(ConversationRun.status.in_(statuses))
        if message_id is not None:
            stmt = stmt.where(ConversationRun.message_id == message_id)
        if message_ids is not None:
            stmt = stmt.where(ConversationRun.message_id.in_(message_ids))
        stmt = stmt.order_by(desc(ConversationRun.updated_at)).limit(limit).offset(offset)
        return stmt

    async def list_conversation_runs(
        self,
        conversation_id: str,
        *,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        message_id: str | None = None,
        message_ids: Sequence[str] | None = None,
        limit: int | None = 50,
        offset: int = 0,
    ) -> list[ConversationRunData]:
        """List runs for a conversation, newest first."""
        try:
            statuses_tuple = tuple(statuses) if statuses is not None else None
            message_ids_tuple = tuple(message_ids) if message_ids is not None else None
            if statuses_tuple == ():
                return []
            if message_ids_tuple == ():
                return []
            async with self.async_session_factory() as session:
                stmt = self._conversation_runs_query(
                    conversation_id,
                    status=status,
                    statuses=statuses_tuple,
                    message_id=message_id,
                    message_ids=message_ids_tuple,
                    limit=limit,
                    offset=offset,
                )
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

    async def count_goal_background_turns(
        self,
        conversation_id: str,
        *,
        since: datetime,
        exclude_root_call_id: str,
    ) -> GoalBackgroundTurnCountsData:
        """Count prior hidden goal runs for both budget windows in one query."""
        goal_root_call = or_(
            ConversationRun.root_call_id.like(f"{_escape_like_pattern('goal_start_')}%", escape="\\"),
            ConversationRun.root_call_id.like(f"{_escape_like_pattern('goal_progress_')}%", escape="\\"),
            ConversationRun.root_call_id.like(f"{_escape_like_pattern('goal_wake_')}%", escape="\\"),
        )
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(
                        func.count().filter(ConversationRun.started_at >= since).label("daily_count"),
                        func.count().label("total_count"),
                    )
                    .select_from(ConversationRun)
                    .where(
                        ConversationRun.conversation_id == conversation_id,
                        goal_root_call,
                        ConversationRun.root_call_id != exclude_root_call_id,
                    )
                )
                row = (await session.execute(stmt)).one()
                return GoalBackgroundTurnCountsData(
                    daily_count=int(row.daily_count),
                    total_count=int(row.total_count),
                )
        except SQLAlchemyError as e:
            logger.error(
                "Failed to count goal background turns",
                event="goal_background_turn_count_failed",
                data={"conversation_id": conversation_id, "error_type": type(e).__name__},
                exc_info=True,
            )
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
                    value=marker.value,
                    created_at=marker.created_at,
                    updated_at=marker.updated_at,
                    resolved_at=marker.resolved_at,
                )
                session.add(db_marker)
                await session.commit()
                await notify_conversation_stream_changed(marker.conversation_id)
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
                if typing_cast(str, db_marker.state) == "resolved" and db_marker.resolved_at is None:
                    db_marker.resolved_at = db_marker.updated_at

                await session.commit()
                await notify_conversation_stream_changed(db_marker.conversation_id)
                return self._conversation_marker_to_data(db_marker)
        except SQLAlchemyError as e:
            logger.error(f"Failed to update conversation marker {marker_id}: {e}")
            raise

    async def resolve_conversation_marker(self, marker_id: str) -> ConversationMarkerData | None:
        """Resolve a conversation marker."""
        now = utc_now_naive()
        async with self.async_session_factory() as session, session.begin():
            await session.execute(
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
            result = await session.execute(
                select(ConversationMarker).where(ConversationMarker.id == marker_id).with_for_update()
            )
            marker = result.scalar_one_or_none()
            if marker is None:
                return None
            marker.state = "resolved"
            marker.updated_at = now
            marker.resolved_at = now
            await self._clear_goal_attention_reminders_in_session(session, [marker])
        await notify_conversation_stream_changed(marker.conversation_id)
        return self._conversation_marker_to_data(marker)

    async def resolve_conversation_attention_markers(
        self,
        *,
        conversation_id: str,
        user_id: str,
        marker_ids: Sequence[str],
    ) -> list[ConversationMarkerData] | None:
        """Validate and resolve an attention-marker batch atomically."""
        now = utc_now_naive()
        async with self.async_session_factory() as session, session.begin():
            await session.execute(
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
            result = await session.execute(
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
            await self._clear_goal_attention_reminders_in_session(session, markers)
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
        now = utc_now_naive()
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
                      AND part.started_at >= instance.updated_at AT TIME ZONE 'UTC'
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
        # A failed or cancelled replacement may still owe its predecessor a restored review; one statement finds
        # the predecessors still listing such a replacement, and only those replacements take the restore path,
        # before any marker is projected so projections see the restored predecessors.
        rejected_ids = sorted(
            artifact.id
            for artifact in artifacts
            if artifact.draft is None and artifact.state.get("stream_status") in ("error", "cancelled")
        )
        pending_restores: set[str] = set()
        if rejected_ids:
            superseded_by = ConversationMarker.value["superseded_by_artifact_ids"]
            restore_result = await session.execute(
                select(superseded_by).where(
                    ConversationMarker.kind == "needs_review",
                    ConversationMarker.source_type == "artifact",
                    superseded_by.has_any(pg_array(rejected_ids)),
                )
            )
            listed = {artifact_id for (ids,) in restore_result.all() for artifact_id in ids}
            pending_restores = listed.intersection(rejected_ids)

        changed_conversations: set[str] = set()
        for artifact in artifacts:
            if artifact.id in pending_restores and await self._restore_superseded_artifact_review(
                session, artifact, projector
            ):
                changed_conversations.add(artifact.conversation_id)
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

    async def update_db_artifact(
        self,
        artifact_id: str,
        artifact_type: str,
        review_marker_projection_factory: Callable[
            [dict[str, Any]],
            ArtifactReviewMarkerProjection,
        ]
        | None,
        **artifact_updates: Any,
    ) -> dict[str, Any] | None:
        """Update an artifact type and its affected markers atomically.

        Callers must explicitly pass the marker factory when review metadata
        changes. The factory receives the locked, updated catalog row.
        """
        changed_conversations: set[str] = set()
        try:
            async with self.async_session_factory() as session:
                row = await self._update_db_artifact_in_session(
                    session,
                    artifact_id,
                    **artifact_updates,
                )
                if row is None:
                    return None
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
                await session.commit()
        except SQLAlchemyError as e:
            logger.error(f"Failed to update artifact {artifact_id!r} with review projection: {e}")
            raise

        await notify_conversation_streams_changed(changed_conversations)
        return row

    async def archive_db_artifact(
        self,
        artifact_id: str,
        artifact_type: str,
    ) -> bool:
        """Archive a type and resolve its active review markers atomically."""
        try:
            async with self.async_session_factory() as session:
                archived = await self._archive_db_artifact_in_session(session, artifact_id)
                conversation_ids = (
                    await self._resolve_artifact_review_markers_in_session(session, artifact_type) if archived else []
                )
                await session.commit()
        except SQLAlchemyError as e:
            logger.error(f"Failed to archive artifact {artifact_id!r}: {e}")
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
        offset: int = 0,
    ) -> Select[tuple[ConversationMarker]]:
        clauses = self._marker_filter_clauses(
            conversation_id=conversation_id,
            user_id=user_id,
            kind=kind,
            state=state,
        )
        stmt = select(ConversationMarker).where(*clauses).order_by(desc(ConversationMarker.updated_at))
        if offset:
            stmt = stmt.offset(offset)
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
        offset: int = 0,
    ) -> list[ConversationMarkerData]:
        """List markers for a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = self._conversation_markers_query(
                    conversation_id,
                    user_id=user_id,
                    kind=kind,
                    state=state,
                    limit=limit,
                    offset=offset,
                )
                result = await session.execute(stmt)
                return [self._conversation_marker_to_data(marker) for marker in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list conversation markers for {conversation_id}: {e}")
            raise

    async def list_conversation_markers_for_conversations(
        self,
        conversation_ids: Sequence[str],
        *,
        user_id: str | None = None,
        kind: str | None = None,
        state: str | None = None,
        limit_per_conversation: int | None = 100,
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
            async with self.async_session_factory() as session:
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
                result = await session.execute(stmt)
                return [self._conversation_marker_to_data(marker) for marker in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list conversation markers for {len(conversation_scope)} conversations: {e}")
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

    @staticmethod
    def _conversation_metrics_query(conversation_id: str) -> Select[tuple[ExecutionMetric]]:
        stmt = (
            select(ExecutionMetric)
            .where(ExecutionMetric.conversation_id == conversation_id)
            .order_by(ExecutionMetric.timestamp)
        )

        return stmt

    async def get_conversation_metrics(self, conversation_id: str) -> list[ExecutionMetricData]:
        """Get all execution metrics for a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = self._conversation_metrics_query(conversation_id)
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

    async def get_attachments_by_ids(
        self, attachment_ids: Sequence[str], *, session: AsyncSession
    ) -> list[AttachmentData]:
        """Read an attachment batch without opening nested sessions."""
        if not attachment_ids:
            return []
        result = await session.execute(select(Attachment).where(Attachment.id.in_(attachment_ids)))
        return [self._attachment_to_data(row) for row in result.scalars().all()]

    async def update_attachment_metadata(self, attachment_id: str, metadata: dict[str, Any]) -> bool:
        """Replace attachment metadata while preserving the durable original row."""
        try:
            async with self.async_session_factory() as session:
                db_attachment = await session.get(Attachment, attachment_id)
                if not db_attachment:
                    logger.error(f"update_attachment_metadata: row not found id={attachment_id}")
                    return False
                db_attachment.extra_metadata = metadata
                await session.commit()
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to update attachment {attachment_id} metadata: {e}")
            raise

    async def merge_attachment_metadata(self, attachment_id: str, patch: dict[str, Any]) -> bool:
        """Set the keys of ``patch`` in an attachment's metadata in one UPDATE, keeping every other key."""
        try:
            async with self.async_session_factory() as session:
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
                await session.commit()
                return (result.rowcount or 0) > 0
        except SQLAlchemyError as e:
            logger.error(f"Failed to merge attachment {attachment_id} metadata: {e}")
            raise

    async def delete_attachment(self, attachment_id: str) -> bool:
        """Delete an attachment record."""
        return await self._delete_by_id(Attachment, attachment_id, "attachment")

    @staticmethod
    def _conversation_attachments_query(
        conversation_id: str, *, file_type: str | None = None, limit: int = 100
    ) -> Select[tuple[Attachment]]:
        stmt = select(Attachment).where(
            Attachment.conversation_id == conversation_id,
            _attachment_not_held_by_draft(),
        )

        if file_type:
            stmt = stmt.where(Attachment.file_type == file_type)

        stmt = stmt.order_by(Attachment.uploaded_at.desc()).limit(limit)

        return stmt

    async def get_conversation_attachments(
        self,
        conversation_id: str,
        file_type: str | None = None,
        limit: int = 100,
    ) -> list[AttachmentData]:
        """Get attachments for a conversation with optional filtering."""
        try:
            async with self.async_session_factory() as session:
                stmt = self._conversation_attachments_query(conversation_id, file_type=file_type, limit=limit)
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
        file_types: Sequence[str] | None = None,
        size_category: str | None = None,
        conversation_id: str | None = None,
        agent_id: str | None = None,
        viewer_user_id: str | None = None,
        scope_partition_key: str | None = None,
        limit: int = 100,
        offset: int = 0,
        source: str | None = None,
        content_hash: str | None = None,
        filename: str | None = None,
        content_type: str | None = None,
        uploaded_before: datetime | None = None,
        *,
        session: AsyncSession | None = None,
    ) -> list[AttachmentData]:
        """Search attachments by various criteria."""
        try:
            async with session_scope(self, session) as scoped:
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
                        uploaded_before=uploaded_before,
                    )
                )
                stmt = stmt.order_by(Attachment.uploaded_at.desc(), Attachment.id.desc()).offset(offset).limit(limit)

                result = await scoped.execute(stmt)
                attachments = result.scalars().all()

                return [self._attachment_to_data(att) for att in attachments]

        except SQLAlchemyError as e:
            logger.error(f"Failed to search attachments: {e}")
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
        offset: int,
    ) -> tuple[list[AttachmentData], int]:
        """One page of matching attachments, newest first, with the total match count from the same statement.

        ``generated`` selects agent-produced attachments (a provenance ``source`` tag) when true and user uploads
        when false. An empty page returns a zero total.
        """
        try:
            async with self.async_session_factory() as session:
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
                stmt = (
                    select(Attachment, func.count().over().label("total"))
                    .where(*filters)
                    .order_by(Attachment.uploaded_at.desc(), Attachment.id.desc())
                    .offset(offset)
                    .limit(limit)
                )
                rows = (await session.execute(stmt)).all()
                total = int(rows[0].total) if rows else 0
                return [self._attachment_to_data(row.Attachment) for row in rows], total
        except SQLAlchemyError as e:
            logger.error(
                "Attachment search failed",
                event="attachments.search.failed",
                data={"error_class": type(e).__name__},
                exc_info=False,
            )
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
        try:
            async with session_scope(self, session) as scoped:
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
        except SQLAlchemyError as e:
            logger.error(f"Failed to count attachments: {e}")
            raise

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
        uploaded_before: datetime | None = None,
    ) -> list[Any]:
        filters: list[Any] = [_attachment_not_held_by_draft()]
        if query:
            filters.append(Attachment.filename.ilike(f"%{query}%"))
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
        if uploaded_before is not None:
            filters.append(Attachment.uploaded_at < uploaded_before)
        if viewer_user_id is not None:
            scope_filter = (
                true() if scope_partition_key is None else Conversation.scope_partition_key == scope_partition_key
            )
            linked_visible = and_(
                Attachment.conversation_id.is_not(None),
                exists().where(
                    Conversation.id == Attachment.conversation_id,
                    Conversation.is_active,
                    scope_filter,
                    self._conversation_grant_exists(user_id=viewer_user_id, required_access_level="viewer"),
                ),
            )
            unlinked_visible = and_(
                Attachment.conversation_id.is_(None),
                Attachment.extra_metadata["uploaded_by_user_id"].as_string() == viewer_user_id,
            )
            filters.append(or_(linked_visible, unlinked_visible))
        return filters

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
                if conversation_id and not typing_cast(str | None, db_attachment.conversation_id):
                    db_attachment.conversation_id = conversation_id
                await session.commit()
                return True

        except SQLAlchemyError as e:
            logger.error(f"Failed to update attachment {attachment_id} part: {e}")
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
                "AND (is_active = true OR :include_archived) FOR SHARE"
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
        # Archival gates creation, while existing instances remain readable and
        # retain their interaction state (including viewed). Keep the same
        # locked catalog-version check for these updates.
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
        *,
        supersedes_artifact_id: str | None = None,
    ) -> bool:
        if artifact.draft is not None:
            # A draft is invisible to the user until published; publication projects its marker.
            return False
        predecessor_changed = await self._resolve_superseded_artifact_review(session, artifact, supersedes_artifact_id)
        if projector is None:
            return predecessor_changed

        restored_predecessor = await self._restore_superseded_artifact_review(session, artifact, projector)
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
            return restored_predecessor or predecessor_changed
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

    async def _restore_superseded_artifact_review(
        self,
        session: AsyncSession,
        replacement: ArtifactData,
        projector: ArtifactReviewMarkerProjector,
    ) -> bool:
        """Keep the earlier review actionable if a completed draft is later rejected."""
        if replacement.state.get("stream_status") not in ("error", "cancelled"):
            return False
        replacement_value = await session.scalar(
            select(ConversationMarker.value).where(
                ConversationMarker.conversation_id == replacement.conversation_id,
                ConversationMarker.kind == "needs_review",
                ConversationMarker.source_type == "artifact",
                ConversationMarker.source_id == replacement.id,
            )
        )
        # An older compare choice can reject an intermediate version while its
        # newer revision remains usable. Keep the whole ancestor chain retired.
        if replacement_value and replacement_value.get("superseded_by_artifact_ids"):
            return False
        result = await session.execute(
            select(ConversationMarker)
            .where(
                ConversationMarker.conversation_id == replacement.conversation_id,
                ConversationMarker.kind == "needs_review",
                ConversationMarker.source_type == "artifact",
                ConversationMarker.value["superseded_by_artifact_ids"].contains([replacement.id]),
            )
            .with_for_update()
        )
        db_marker = result.scalar_one_or_none()
        if db_marker is None:
            return False
        value = dict(db_marker.value)
        remaining = [
            artifact_id for artifact_id in value["superseded_by_artifact_ids"] if artifact_id != replacement.id
        ]
        if remaining:
            value["superseded_by_artifact_ids"] = remaining
        else:
            was_active = value.pop("superseded_review_was_active")
            del value["superseded_by_artifact_ids"]
            db_marker.value = value
            # Never lock a second artifact after the conversation: an interaction
            # on that artifact acquires its artifact lock before the conversation.
            predecessor = await session.get(ArtifactInstance, db_marker.source_id)
            if predecessor is not None:
                await self._restore_superseded_artifact_review(session, self._artifact_to_data(predecessor), projector)
            if was_active and predecessor is not None:
                existing = self._conversation_marker_to_data(db_marker).model_copy(
                    update={"state": "active", "resolved_at": None, "value": value}
                )
                restored = projector(self._artifact_to_data(predecessor), existing)
                if restored is not None:
                    db_marker.state = restored.state
                    db_marker.resolved_at = restored.resolved_at
        db_marker.value = value
        db_marker.updated_at = utc_now_naive()
        return True

    @staticmethod
    async def _resolve_superseded_artifact_review(
        session: AsyncSession,
        replacement: ArtifactData,
        supersedes_artifact_id: str | None,
    ) -> bool:
        """Retire only an explicit predecessor, inside the replacement's write transaction."""
        if supersedes_artifact_id is None:
            return False
        if type(supersedes_artifact_id) is not str or not ARTIFACT_ID_PATTERN.fullmatch(supersedes_artifact_id):
            raise ValueError("Superseded artifact must be an exact artifact ID")
        if supersedes_artifact_id == replacement.id:
            raise ValueError("An artifact cannot supersede itself")
        if replacement.state.get("stream_status") not in (None, "complete"):
            return False

        # Conversation/type membership is immutable; a read validates the
        # reference without reversing the artifact -> conversation lock order.
        predecessor = await session.scalar(
            select(ArtifactInstance.id).where(
                ArtifactInstance.id == supersedes_artifact_id,
                ArtifactInstance.conversation_id == replacement.conversation_id,
                ArtifactInstance.artifact_type == replacement.artifact_type,
            )
        )
        if predecessor is None:
            raise ValueError("Superseded artifact must exist in the same conversation and have the same type")

        db_marker = await session.scalar(
            select(ConversationMarker)
            .where(
                ConversationMarker.conversation_id == replacement.conversation_id,
                ConversationMarker.kind == "needs_review",
                ConversationMarker.source_type == "artifact",
                ConversationMarker.source_id == supersedes_artifact_id,
            )
            .with_for_update()
        )
        if db_marker is None:
            return False
        value = dict(db_marker.value)
        replacements = value.get("superseded_by_artifact_ids", [])
        if replacement.id not in replacements:
            value["superseded_by_artifact_ids"] = [*replacements, replacement.id]
        value.setdefault("superseded_review_was_active", db_marker.state == "active")
        now = utc_now_naive()
        db_marker.value = value
        db_marker.state = "resolved"
        db_marker.resolved_at = db_marker.resolved_at or now
        db_marker.updated_at = now
        return True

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

    async def resolve_terminal_approval_markers(self) -> int:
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
        async with self.async_session_factory() as session, session.begin():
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
            return result.rowcount

    async def create_artifact(
        self,
        artifact: ArtifactData,
        *,
        review_marker_projection: ArtifactPersistenceProjection,
        supersedes_artifact_id: str | None = None,
    ) -> ArtifactData:
        """Create an artifact and its review markers in one transaction."""
        return await self.create_artifact_with_system_events(
            artifact,
            (),
            review_marker_projection=review_marker_projection,
            supersedes_artifact_id=supersedes_artifact_id,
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
        system_events: Sequence[dict[str, Any]],
        *,
        review_marker_projection: ArtifactPersistenceProjection,
        supersedes_artifact_id: str | None = None,
    ) -> ArtifactData:
        """Create an artifact and its deterministic replay context in one transaction."""
        if artifact.artifact_type != review_marker_projection.artifact_type:
            raise ValueError("Artifact type does not match its review marker projection")
        try:
            async with self.async_session_factory() as session:
                review_marker_projector = await self._lock_artifact_review_marker_projection(
                    session,
                    review_marker_projection,
                )
                draft = artifact.draft
                if draft is not None:
                    if system_events:
                        raise ValueError("A draft artifact has no replay context until it is published")
                    if draft.of_artifact_id is not None:
                        raise ValueError("Draft revisions are forked from their published artifact")
                    await self._fence_artifact_draft_writer(session, artifact.conversation_id)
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
                session.add(db_artifact)
                await self._upsert_system_events_or_bump_conversation_activity(
                    session,
                    conversation_id=artifact.conversation_id,
                    system_events=system_events,
                )
                await session.flush()
                created = self._artifact_to_data(db_artifact)
                marker_changed = await self._project_artifact_review_marker(
                    session,
                    created,
                    review_marker_projector,
                    supersedes_artifact_id=supersedes_artifact_id,
                )
                await session.commit()
                if marker_changed:
                    await notify_conversation_stream_changed(artifact.conversation_id)
                return created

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
                    .where(
                        ArtifactInstance.conversation_id == conversation_id,
                        ArtifactInstance.draft_owner_call_id.is_(None),
                    )
                    .order_by(ArtifactInstance.created_at, ArtifactInstance.id)
                )
                result = await session.execute(stmt)
                artifacts = result.scalars().all()

                return [self._artifact_to_data(a) for a in artifacts]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get artifacts for conversation {conversation_id}: {e}")
            raise

    async def get_artifacts_by_ids(
        self,
        conversation_id: str,
        artifact_ids: Sequence[str],
    ) -> list[ArtifactData]:
        """Get referenced artifacts scoped to a conversation."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(ArtifactInstance).where(
                    ArtifactInstance.conversation_id == conversation_id,
                    ArtifactInstance.id.in_(artifact_ids),
                    ArtifactInstance.draft_owner_call_id.is_(None),
                )
                result = await session.execute(stmt)
                return [self._artifact_to_data(artifact) for artifact in result.scalars().all()]

        except SQLAlchemyError as e:
            logger.error(f"Failed to get artifacts by ID for conversation {conversation_id}: {e}")
            raise

    async def get_artifacts_by_type(
        self,
        artifact_type: str,
        conversation_id: str | None = None,
    ) -> list[ArtifactData]:
        """Get artifacts filtered by type, optionally scoped to a conversation.

        Ordered by ``(created_at, id)`` ascending.
        """
        try:
            async with self.async_session_factory() as session:
                stmt = select(ArtifactInstance).where(
                    ArtifactInstance.artifact_type == artifact_type,
                    ArtifactInstance.draft_owner_call_id.is_(None),
                )
                if conversation_id is not None:
                    stmt = stmt.where(ArtifactInstance.conversation_id == conversation_id)
                stmt = stmt.order_by(ArtifactInstance.created_at, ArtifactInstance.id)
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
        scope_partition_key: str | None = None,
    ) -> list[Any]:
        filters: list[Any] = [
            Conversation.is_active,
            ArtifactInstance.conversation_id == Conversation.id,
            ArtifactInstance.draft_owner_call_id.is_(None),
            self._conversation_grant_exists(user_id=user_id, required_access_level="viewer"),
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
        offset: int = 0,
        scope_partition_key: str | None = None,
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
                            scope_partition_key=scope_partition_key,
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
        scope_partition_key: str | None = None,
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
                            scope_partition_key=scope_partition_key,
                        )
                    )
                )
                return int((await session.scalar(stmt)) or 0)
        except SQLAlchemyError as e:
            logger.error(f"Failed to count artifacts for user {user_id}: {e}")
            raise

    async def delete_artifact(self, artifact_id: str) -> bool:
        """Delete an artifact and its review marker in one transaction."""
        try:
            async with self.async_session_factory() as session, session.begin():
                result = await session.execute(
                    select(ArtifactInstance).where(ArtifactInstance.id == artifact_id).with_for_update()
                )
                artifact = result.scalar_one_or_none()
                if artifact is None:
                    return False
                conversation_id = typing_cast(str, artifact.conversation_id)
                await session.execute(
                    delete(ConversationMarker).where(
                        ConversationMarker.conversation_id == artifact.conversation_id,
                        ConversationMarker.kind == "needs_review",
                        ConversationMarker.source_type == "artifact",
                        ConversationMarker.source_id == artifact_id,
                    )
                )
                await session.delete(artifact)
            await notify_conversation_stream_changed(conversation_id)
            return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete artifact {artifact_id}: {e}")
            raise

    async def update_artifact_state(
        self,
        artifact_id: str,
        state: dict[str, Any],
        *,
        review_marker_projection: ArtifactPersistenceProjection,
    ) -> ArtifactData | None:
        """Update an artifact's state (user interaction state like sent, cancelled, etc.)."""
        try:
            artifact, _previous_state = await self._update_artifact_state_locked(
                artifact_id,
                state,
                review_marker_projection=review_marker_projection,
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
        *,
        expected_content: dict[str, Any] | None = None,
        review_marker_projection: ArtifactPersistenceProjection,
    ) -> tuple[ArtifactData | None, dict[str, Any], bool]:
        """Update artifact state under lock only if expected current state values still match."""
        try:
            async with self.async_session_factory() as session:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    session,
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
                if json_values_equal(next_state, previous_state):
                    return self._artifact_to_data(db_artifact), previous_state, True

                db_artifact.state = next_state
                flag_modified(db_artifact, "state")
                db_artifact.updated_at = utc_now_aware()
                await self._bump_conversation_activity_for_artifact(session, db_artifact.conversation_id)
                updated_artifact = self._artifact_to_data(db_artifact)
                marker_changed = await self._project_artifact_review_marker(
                    session,
                    updated_artifact,
                    review_marker_projector,
                )
                approval_marker_changed = await self._project_terminal_approval_marker(
                    session,
                    updated_artifact,
                    review_marker_projection,
                )

                await session.commit()
                if (
                    marker_changed
                    or approval_marker_changed
                    or isinstance(review_marker_projection, ApprovalArtifactPersistenceProjection)
                ):
                    await notify_conversation_stream_changed(updated_artifact.conversation_id)
                return updated_artifact, previous_state, True

        except SQLAlchemyError as e:
            logger.error(f"Failed to conditionally update artifact state {artifact_id}: {e}")
            raise

    async def _update_artifact_state_locked(
        self,
        artifact_id: str,
        state: dict[str, Any],
        *,
        review_marker_projection: ArtifactPersistenceProjection,
    ) -> tuple[ArtifactData | None, dict[str, Any]]:
        async with self.async_session_factory() as session:
            db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                session,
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
            await self._bump_conversation_activity_for_artifact(session, db_artifact.conversation_id)
            updated_artifact = self._artifact_to_data(db_artifact)
            marker_changed = await self._project_artifact_review_marker(
                session,
                updated_artifact,
                review_marker_projector,
            )

            await session.commit()
            if marker_changed:
                await notify_conversation_stream_changed(updated_artifact.conversation_id)
            return updated_artifact, previous_state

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
        review_marker_projection: ArtifactReviewMarkerProjection,
    ) -> tuple[ArtifactData | None, dict[str, Any]]:
        """Update artifact state and upsert deterministic system-event parts atomically."""
        try:
            async with self.async_session_factory() as session:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    session,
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
                marker_changed = await self._project_artifact_review_marker(
                    session,
                    updated_artifact,
                    review_marker_projector,
                )

                await session.commit()
                if conversation_changed or marker_changed:
                    await notify_conversation_stream_changed(updated_artifact.conversation_id)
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
        expected_content: dict[str, Any] | None = None,
        system_event_builder: Callable[
            [ArtifactData, dict[str, Any]],
            Awaitable[Sequence[dict[str, Any]]] | Sequence[dict[str, Any]],
        ]
        | None = None,
        review_marker_projection: ArtifactReviewMarkerProjection,
    ) -> tuple[ArtifactData | None, dict[str, Any], bool]:
        """Update artifact state and upsert deterministic system-event parts atomically if state matches."""
        try:
            async with self.async_session_factory() as session:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    session,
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
                marker_changed = await self._project_artifact_review_marker(
                    session,
                    updated_artifact,
                    review_marker_projector,
                )

                await session.commit()
                if conversation_changed or marker_changed:
                    await notify_conversation_stream_changed(updated_artifact.conversation_id)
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
        bump_conversation_activity: bool = True,
        *,
        review_marker_projection: ArtifactReviewMarkerProjection,
    ) -> ArtifactData | None:
        """Update an artifact's content (agent updating an existing artifact)."""
        try:
            async with self.async_session_factory() as session:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    session,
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
                    await self._bump_conversation_activity_for_artifact(session, db_artifact.conversation_id)
                updated_artifact = self._artifact_to_data(db_artifact)
                marker_changed = await self._project_artifact_review_marker(
                    session,
                    updated_artifact,
                    review_marker_projector,
                )

                await session.commit()
                if marker_changed:
                    await notify_conversation_stream_changed(updated_artifact.conversation_id)
                return updated_artifact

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
        expected_updated_at: str | None = None,
        system_event_builder: Callable[
            [ArtifactData, dict[str, Any]],
            Awaitable[Sequence[dict[str, Any]]] | Sequence[dict[str, Any]],
        ]
        | None = None,
        review_marker_projection: ArtifactReviewMarkerProjection,
    ) -> ArtifactData | None:
        """Update artifact content and upsert deterministic system-event parts atomically."""
        try:
            async with self.async_session_factory() as session:
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    session,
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
                marker_changed = await self._project_artifact_review_marker(
                    session,
                    updated_artifact,
                    review_marker_projector,
                )

                await session.commit()
                if marker_changed:
                    await notify_conversation_stream_changed(updated_artifact.conversation_id)
                return updated_artifact

        except SQLAlchemyError as e:
            logger.error(f"Failed to update artifact content and system events {artifact_id}: {e}")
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
        content: dict[str, Any],
        state: dict[str, Any],
        updated_by_part_id: str,
        system_events: Sequence[dict[str, Any]] = (),
        expected_version: int | None = None,
        *,
        expected_content_hash: str | None = None,
        content_transformer: Callable[[ArtifactData], dict[str, Any]] | None = None,
        system_event_builder: Callable[
            [ArtifactData],
            Awaitable[Sequence[dict[str, Any]]] | Sequence[dict[str, Any]],
        ]
        | None = None,
        review_marker_projection: ArtifactReviewMarkerProjection,
        supersedes_artifact_id: str | None = None,
        published_draft_revision_id: str | None = None,
        selected_draft: ArtifactData | None = None,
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
            async with self.async_session_factory() as session:
                if selected_draft is not None:
                    await self._fence_artifact_draft_writer(session, selected_draft.conversation_id)
                db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                    session,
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
                    revision = await session.scalar(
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

                self._raise_if_artifact_version_mismatch(db_artifact, artifact_id, expected_version)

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
                marker_changed = await self._project_artifact_review_marker(
                    session,
                    updated_artifact,
                    review_marker_projector,
                    supersedes_artifact_id=supersedes_artifact_id,
                )
                if published_draft_revision_id is not None:
                    rebased = await session.execute(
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
                    if typing_cast(Any, rebased).rowcount != 1:
                        raise ArtifactContentConflict(
                            f"Draft revision {published_draft_revision_id!r} was published concurrently"
                        )
                await session.commit()
                if conversation_changed or marker_changed:
                    await notify_conversation_stream_changed(updated_artifact.conversation_id)
                return updated_artifact

        except SQLAlchemyError as e:
            logger.error(f"Failed to update artifact content/state and system events {artifact_id}: {e}")
            raise

    async def get_artifact_draft_revision(self, artifact_id: str, owner_call_id: str) -> ArtifactData | None:
        """The draft revision of a published artifact held by one delegated execution."""
        async with self.async_session_factory() as session:
            db_artifact = await session.scalar(
                select(ArtifactInstance).where(
                    ArtifactInstance.draft_of_artifact_id == artifact_id,
                    ArtifactInstance.draft_owner_call_id == owner_call_id,
                )
            )
            return self._artifact_to_data(db_artifact) if db_artifact is not None else None

    async def fork_artifact_draft_revision(
        self,
        artifact_id: str,
        *,
        draft_id: str,
        conversation_id: str,
        owner_call_id: str,
        publisher_call_id: str | None,
    ) -> ArtifactData:
        """Return the execution's draft revision of a published artifact, copying it on first write."""
        async with self.async_session_factory() as session, session.begin():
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
        system_event_builder: Callable[[ArtifactData], Awaitable[Sequence[dict[str, Any]]]],
        review_marker_projection: ArtifactPersistenceProjection,
    ) -> ArtifactData:
        """Make a root-presentable new-artifact draft visible, writing the replay context it withheld."""
        async with self.async_session_factory() as session:
            if selected_draft.id != artifact_id:
                raise ValueError("Selected draft id does not match the publication target")
            await self._fence_artifact_draft_writer(session, selected_draft.conversation_id)
            db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                session, artifact_id, review_marker_projection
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
                session,
                conversation_id=conversation_id,
                system_events=await system_event_builder(published),
            )
            await self._project_artifact_review_marker(session, published, review_marker_projector)
            await session.commit()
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
    ) -> ArtifactData:
        """Hand a child's draft to the nested manager that presented it; that manager's parent publishes next."""
        try:
            async with self.async_session_factory() as session, session.begin():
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

    async def get_artifact_draft_states(self, artifact_ids: Sequence[str]) -> dict[str, bool]:
        """For each existing artifact among ``artifact_ids``: whether it is an unpublished draft."""
        if not artifact_ids:
            return {}
        async with self.async_session_factory() as session:
            rows = await session.execute(
                select(ArtifactInstance.id, ArtifactInstance.draft_owner_call_id.is_not(None)).where(
                    ArtifactInstance.id.in_(list(artifact_ids))
                )
            )
            return {typing_cast(str, artifact_id): bool(is_draft) for artifact_id, is_draft in rows.all()}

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
                await session.execute(
                    text(
                        "UPDATE conversations "
                        "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now), "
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
                    "UPDATE conversations "
                    "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamp), :now), "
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
        system_event: dict[str, Any],
        artifact_id: str,
        action_name: str,
        event_limit: int,
        review_marker_projection: ArtifactReviewMarkerProjection,
        expected_updated_at: str | None = None,
        outbox_intent: tuple[str, dict[str, Any]] | None = None,
    ) -> bool:
        """Persist an artifact action against the catalog policy loaded by its caller."""
        from framework.services.outbox_service import enqueue_outbox_in_session, schedule_outbox_apply

        outbox_id: str | None = None
        async with self.async_session_factory() as session, session.begin():
            db_artifact, review_marker_projector = await self._lock_artifact_for_review_projection(
                session,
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
            count_result = await session.execute(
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
                session,
                conversation_id=conversation_id,
                system_events=(system_event,),
            )
            if outbox_intent is not None:
                outbox_id = await enqueue_outbox_in_session(session, outbox_intent[0], outbox_intent[1])
            if action_name in review_marker_projection.review_resolves_on:
                artifact = self._artifact_to_data(db_artifact)
                artifact = artifact.model_copy(update={"state": {**artifact.state, action_name: True}})
                await self._project_artifact_review_marker(
                    session,
                    artifact,
                    review_marker_projector,
                )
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

    # ==========================================================================
    # Agent-Tool assignment operations (agent_tools table)
    # ==========================================================================

    # --- Agent-resource junctions (knowledge_bases, skills, artifacts) ---
    # Same shape for all three: assign/unassign/get. Membership is the
    # whole contract — no per-assignment config is stored.

    # Inverse of ``_get_resource_ids``: starts from a resource id list and
    # returns the agent names bound to each. Powers the ``agents`` chip column
    # on the SPA's KB / Skills / Artifact-Types settings tables.

    # ==========================================================================
    # Skill catalog CRUD (skills + skill_files tables).
    # ==========================================================================

    # ==========================================================================
    # Artifact catalog CRUD (artifacts table — distinct from artifact_instances).
    # ==========================================================================

    # ==========================================================================
    # Mention type catalog CRUD (mention_types table).
    # ==========================================================================

    async def get_user_settings(self, user_id: str, *, session: AsyncSession | None = None) -> UserSettingsData | None:
        """Get user settings by Auth0 user ID."""
        try:
            async with session_scope(self, session) as scoped:
                stmt = select(UserSettings).where(UserSettings.user_id == user_id)
                result = await scoped.execute(stmt)
                db_settings = result.scalar_one_or_none()
                return self._user_settings_to_data(db_settings) if db_settings else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get user settings for {user_id}: {e}")
            raise

    async def upsert_user_settings(
        self,
        user_id: str,
        settings: dict[str, Any],
        *,
        validate_merged: Callable[[Any], dict[str, Any]],
    ) -> UserSettingsData:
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
                    existing_settings = validate_merged(db_settings.settings)
                    merged_settings = _deep_merge_settings(existing_settings, settings)
                    db_settings.settings = validate_merged(merged_settings)
                    db_settings.updated_at = now
                return self._user_settings_to_data(db_settings)
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert user settings for {user_id}: {e}")
            raise

    async def replace_user_settings(self, user_id: str, settings: dict[str, Any]) -> UserSettingsData:
        """Create or atomically replace a user's settings document."""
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
                    db_settings.settings = settings
                    db_settings.updated_at = now
                return self._user_settings_to_data(db_settings)
        except SQLAlchemyError as e:
            logger.error(f"Failed to replace user settings for {user_id}: {e}")
            raise

    # Prompt config operations
    async def get_prompt_config(
        self, agent_id: str, user_id: str | None, *, session: AsyncSession | None = None
    ) -> PromptConfigData | None:
        """Get a prompt config row for an agent/user scope."""
        try:
            async with session_scope(self, session) as scoped_session:
                stmt = select(PromptConfig).where(PromptConfig.agent_id == agent_id)
                if user_id is None:
                    stmt = stmt.where(PromptConfig.user_id.is_(None))
                else:
                    stmt = stmt.where(PromptConfig.user_id == user_id)
                result = await scoped_session.execute(stmt)
                db_config = result.scalar_one_or_none()
                return self._prompt_config_to_data(db_config) if db_config else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get prompt config for agent_id={agent_id} user_id={user_id}: {e}")
            raise

    async def list_prompt_configs_with_defaults(self, user_id: str | None) -> list[PromptConfigData]:
        """List tenant defaults and, when requested, one user's overrides."""
        try:
            async with self.async_session_factory() as session:
                scope = (
                    PromptConfig.user_id.is_(None)
                    if user_id is None
                    else or_(PromptConfig.user_id.is_(None), PromptConfig.user_id == user_id)
                )
                stmt = select(PromptConfig).where(scope)
                result = await session.execute(stmt)
                return [self._prompt_config_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list prompt configs with defaults for user_id={user_id}: {e}")
            raise

    async def seed_agent_prompt_snapshot_in_session(
        self,
        session: AsyncSession,
        *,
        agent_id: str,
        block_ids: list[str],
        snapshot_blocks: list[PromptBlockSnapshot],
        actor_user_id: str | None,
        configuration_source: str = "system_default",
    ) -> int:
        """Create or converge an agent's prompt snapshot in one transaction."""
        # Bootstrap can run concurrently on several service instances. Lock the
        # stable parent row so only one transaction can observe a missing seed.
        await session.execute(select(Agent.id).where(Agent.id == agent_id).with_for_update())
        config_result = await session.execute(
            select(PromptConfig).where(
                PromptConfig.agent_id == agent_id,
                PromptConfig.user_id.is_(None),
            )
        )
        config = config_result.scalar_one_or_none()
        owned_result = await session.execute(
            select(PromptBlock).where(
                PromptBlock.owner_agent_id == agent_id,
                PromptBlock.is_active.is_(True),
            )
        )
        owned_by_name = {row.name: row for row in owned_result.scalars().all()}
        snapshot_names = {block["block_id"] for block in snapshot_blocks}
        await validate_prompt_block_owners_in_session(
            session,
            [
                *[block.get("owner_scope") for block in snapshot_blocks],
                *[row.owner_scope for name, row in owned_by_name.items() if name in snapshot_names],
            ],
        )
        now = utc_now_naive()
        changed = 0
        if config is None:
            session.add(
                PromptConfig(
                    agent_id=agent_id,
                    user_id=None,
                    block_ids=block_ids,
                    custom_instructions=None,
                    configuration_source=configuration_source,
                    revision=1,
                    created_by_user_id=actor_user_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            changed += 1
        elif (
            typing_cast(str, config.configuration_source) == "system_default"
            and typing_cast(list[str], config.block_ids) != block_ids
        ):
            config.block_ids = block_ids
            config.updated_at = now
            config.revision += 1
            changed += 1
        for block in snapshot_blocks:
            block_id = block["block_id"]
            row = owned_by_name.get(block_id)
            if row is not None:
                next_values = {
                    "description": block["description"],
                    "message": block["message"],
                    "block_type": block["type"],
                    "mode": block["mode"],
                    "scope": block["scope"],
                    "tags": block["tags"],
                    "order_index": block["order"],
                    "ttl": block["ttl"],
                    "body": block["body"],
                    "available": True,
                }
                if all(getattr(row, field) == value for field, value in next_values.items()):
                    continue
                row.previous = self._prompt_block_previous_payload(row)
                for field, value in next_values.items():
                    setattr(row, field, value)
                row.created_by_user_id = actor_user_id
                row.updated_at = now
                row.revision += 1
                changed += 1
                continue
            session.add(
                PromptBlock(
                    id=uuid.uuid4(),
                    name=block_id,
                    owner_agent_id=agent_id,
                    owner_scope=block.get("owner_scope"),
                    description=block["description"],
                    message=block["message"],
                    block_type=block["type"],
                    mode=block["mode"],
                    scope=block["scope"],
                    tags=block["tags"],
                    order_index=block["order"],
                    ttl=block["ttl"],
                    agents=[],
                    body=block["body"],
                    previous=None,
                    available=True,
                    revision=1,
                    created_by_user_id=actor_user_id,
                    created_at=now,
                    updated_at=now,
                    is_active=True,
                )
            )
            changed += 1
        return changed

    async def publish_tenant_prompt_config(
        self,
        *,
        agent_id: str,
        agent_name: str,
        block_ids: list[str],
        custom_instructions: str | None,
        actor_user_id: str,
        expected_revision: int,
        block_mutations: list[dict[str, Any]],
        configuration_source: str = "tenant_custom",
        db_backed_block_ids: list[str],
    ) -> PromptConfigData:
        """Atomically publish tenant composition plus agent-owned block shadows.

        ``db_backed_block_ids`` is the subset of ``block_ids`` that has no code
        registration and therefore must resolve to an active block row; the
        rows are verified inside this transaction so a concurrent delete
        cannot commit a composition referencing a deleted block.

        """
        try:
            async with self.async_session_factory() as session:
                config_result = await session.execute(
                    select(PromptConfig)
                    .join(Agent, Agent.id == PromptConfig.agent_id)
                    .where(PromptConfig.agent_id == agent_id, PromptConfig.user_id.is_(None))
                    .with_for_update(of=(Agent, PromptConfig))
                )
                db_config = config_result.scalar_one_or_none()
                if db_config is None or typing_cast(int, db_config.revision) != expected_revision:
                    raise PromptRevisionConflict(
                        resource_id=agent_id,
                        current_revision=db_config.revision if db_config is not None else None,
                        last_updated=db_config.updated_at if db_config is not None else None,
                        updated_by=db_config.created_by_user_id if db_config is not None else None,
                    )

                owned_by_name = {}
                if block_mutations:
                    owned_result = await session.execute(
                        select(PromptBlock)
                        .where(
                            PromptBlock.name.in_([mutation["block_id"] for mutation in block_mutations]),
                            PromptBlock.owner_agent_id == agent_id,
                            PromptBlock.is_active.is_(True),
                        )
                        .order_by(PromptBlock.name)
                        .with_for_update()
                    )
                    owned_by_name = {row.name: row for row in owned_result.scalars().all()}
                upserts = [mutation for mutation in block_mutations if mutation["action"] != "reset"]
                upsert_names = {mutation["block_id"] for mutation in upserts}
                await validate_prompt_block_owners_in_session(
                    session,
                    [
                        *[mutation.get("owner_scope") for mutation in upserts],
                        *[row.owner_scope for name, row in owned_by_name.items() if name in upsert_names],
                    ],
                )
                shared_revision_names = [
                    mutation["block_id"]
                    for mutation in upserts
                    if mutation["block_id"] not in owned_by_name and mutation.get("expected_revision") is not None
                ]
                shared_revisions = {}
                if shared_revision_names:
                    shared_result = await session.execute(
                        select(PromptBlock.name, PromptBlock.revision).where(
                            PromptBlock.name.in_(shared_revision_names),
                            PromptBlock.owner_agent_id.is_(None),
                            PromptBlock.is_active.is_(True),
                        )
                    )
                    shared_revisions = dict(shared_result.all())
                now = utc_now_naive()
                changed = False
                for mutation in block_mutations:
                    block_id = mutation["block_id"]
                    row = owned_by_name.get(block_id)
                    mutation_revision = mutation.get("expected_revision")
                    if mutation["action"] == "reset":
                        if row is None or mutation_revision is None or row.revision != mutation_revision:
                            raise PromptRevisionConflict(
                                resource_id=block_id,
                                current_revision=row.revision if row is not None else None,
                                last_updated=row.updated_at if row is not None else None,
                                updated_by=row.created_by_user_id if row is not None else None,
                            )
                        row.is_active = False
                        row.available = False
                        row.revision += 1
                        row.updated_at = now
                        changed = True
                        continue

                    if row is None:
                        # First-time shadow creation: a client that CASes on
                        # the catalog sees the shared row's revision, so that
                        # revision is as valid as no expectation at all.
                        if mutation_revision is not None:
                            shared_revision = shared_revisions.get(block_id)
                            if mutation_revision != shared_revision:
                                raise PromptRevisionConflict(resource_id=block_id, current_revision=shared_revision)
                        row = PromptBlock(
                            id=uuid.uuid4(),
                            name=block_id,
                            owner_agent_id=agent_id,
                            owner_scope=mutation.get("owner_scope"),
                            description=mutation["description"],
                            message=mutation["message"],
                            block_type=mutation["type"],
                            mode=mutation["mode"],
                            scope=mutation["scope"],
                            tags=mutation["tags"],
                            order_index=mutation["order"],
                            ttl=mutation["ttl"],
                            agents=[],
                            body=mutation["body"],
                            previous=None,
                            available=mutation["available"],
                            revision=1,
                            created_by_user_id=actor_user_id,
                            created_at=now,
                            updated_at=now,
                            is_active=True,
                        )
                        session.add(row)
                        changed = True
                    else:
                        if mutation_revision is None or row.revision != mutation_revision:
                            raise PromptRevisionConflict(
                                resource_id=block_id,
                                current_revision=row.revision,
                                last_updated=row.updated_at,
                                updated_by=row.created_by_user_id,
                            )
                        next_values = {
                            "description": mutation["description"],
                            "message": mutation["message"],
                            "block_type": mutation["type"],
                            "mode": mutation["mode"],
                            "scope": mutation["scope"],
                            "tags": mutation["tags"],
                            "order_index": mutation["order"],
                            "ttl": mutation["ttl"],
                            "body": mutation["body"],
                            "available": mutation["available"],
                        }
                        if all(getattr(row, field) == value for field, value in next_values.items()):
                            continue
                        row.previous = self._prompt_block_previous_payload(row)
                        row.description = mutation["description"]
                        row.message = mutation["message"]
                        row.block_type = mutation["type"]
                        row.mode = mutation["mode"]
                        row.scope = mutation["scope"]
                        row.tags = mutation["tags"]
                        row.order_index = mutation["order"]
                        row.ttl = mutation["ttl"]
                        row.body = mutation["body"]
                        row.available = mutation["available"]
                        row.created_by_user_id = actor_user_id
                        row.updated_at = now
                        row.revision += 1
                        changed = True

                if db_backed_block_ids:
                    resolved_result = await session.execute(
                        select(PromptBlock.name)
                        .where(
                            PromptBlock.name.in_(db_backed_block_ids),
                            PromptBlock.is_active.is_(True),
                            PromptBlock.available.is_(True),
                            or_(
                                PromptBlock.owner_agent_id == agent_id,
                                and_(
                                    PromptBlock.owner_agent_id.is_(None),
                                    or_(PromptBlock.agents == [], PromptBlock.agents.contains([agent_name])),
                                ),
                            ),
                        )
                        .with_for_update()
                    )
                    resolved_names = set(resolved_result.scalars().all())
                    missing = [name for name in db_backed_block_ids if name not in resolved_names]
                    if missing:
                        raise PromptRevisionConflict(resource_id=missing[0], current_revision=None)

                current_block_ids = typing_cast(list[str], db_config.block_ids)
                current_custom_instructions = typing_cast(str | None, db_config.custom_instructions)
                current_configuration_source = typing_cast(str, db_config.configuration_source)
                config_changed = (
                    current_block_ids != block_ids
                    or current_custom_instructions != custom_instructions
                    or current_configuration_source != configuration_source
                )
                if config_changed or changed:
                    db_config.block_ids = block_ids
                    db_config.custom_instructions = custom_instructions
                    db_config.configuration_source = configuration_source
                    db_config.revision += 1
                    db_config.created_by_user_id = actor_user_id
                    db_config.updated_at = now
                    changed = True
                if changed:
                    await session.commit()
                return self._prompt_config_to_data(db_config)
        except PromptRevisionConflict:
            raise
        except SQLAlchemyError as exc:
            logger.error(f"Failed to atomically publish prompt config for agent_id={agent_id}: {exc}")
            raise

    # Prompt block operations
    async def read_prompt_block_impact(
        self,
        name: str,
        *,
        owner_agent_id: str | None = None,
        authorize: Callable[[PromptBlockData | None], None],
    ) -> tuple[PromptBlockData | None, list[dict[str, Any]]]:
        """Authorize the definition, then enumerate references with one checkout."""
        async with self.async_session_factory() as session:
            result = await session.execute(
                select(PromptBlock).where(
                    PromptBlock.name == name,
                    PromptBlock.is_active.is_(True),
                    PromptBlock.owner_agent_id == owner_agent_id,
                )
            )
            db_block = result.scalar_one_or_none()
            block = self._prompt_block_to_data(db_block) if db_block is not None else None
            authorize(block)
            return block, await self._prompt_block_usage_rows(session, name, owner_agent_id=owner_agent_id)

    async def _prompt_block_usage_rows(
        self, session: AsyncSession, name: str, *, owner_agent_id: str | None
    ) -> list[dict[str, Any]]:
        shadow = exists().where(
            PromptBlock.name == name,
            PromptBlock.owner_agent_id == PromptConfig.agent_id,
            PromptBlock.is_active.is_(True),
        )
        result = await session.execute(
            select(Agent.id, Agent.name, shadow.label("has_override"))
            .join(PromptConfig, PromptConfig.agent_id == Agent.id)
            .where(PromptConfig.block_ids.contains([name]))
            .where(PromptConfig.agent_id == owner_agent_id if owner_agent_id is not None else true())
            .distinct()
            .order_by(Agent.name, Agent.id)
        )
        return [{"id": row.id, "name": row.name, "has_override": row.has_override} for row in result.all()]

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
        owner_agent_id: str | None = None,
        owner_scope: dict[str, str] | None = None,
        body: str | None,
        available: bool,
        created_by_user_id: str | None,
    ) -> PromptBlockData:
        try:
            async with self.async_session_factory() as session:
                await validate_prompt_block_owners_in_session(session, [owner_scope])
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
                    owner_agent_id=owner_agent_id,
                    owner_scope=owner_scope,
                    body=body,
                    previous=None,
                    available=available,
                    revision=1,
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

    async def get_prompt_block(self, name: str, owner_agent_id: str | None = None) -> PromptBlockData | None:
        try:
            async with self.async_session_factory() as session:
                stmt = select(PromptBlock).where(PromptBlock.name == name, PromptBlock.is_active.is_(True))
                if owner_agent_id is None:
                    stmt = stmt.where(PromptBlock.owner_agent_id.is_(None))
                else:
                    stmt = stmt.where(PromptBlock.owner_agent_id == owner_agent_id)
                result = await session.execute(stmt)
                db_block = result.scalar_one_or_none()
                return self._prompt_block_to_data(db_block) if db_block else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get prompt block {name!r}: {e}")
            raise

    async def list_prompt_blocks(
        self,
        agent_name: str | None = None,
        *,
        owner_agent_id: str | None = None,
        include_all_owned: bool = False,
        include_body: bool = True,
        include_previous: bool = True,
        session: AsyncSession | None = None,
    ) -> list[PromptBlockData]:
        try:
            async with session_scope(self, session) as scoped_session:
                stmt = (
                    select(PromptBlock)
                    .where(PromptBlock.is_active.is_(True))
                    .order_by(PromptBlock.order_index.asc().nulls_last(), PromptBlock.name.asc())
                )
                if not include_body:
                    stmt = stmt.options(defer(PromptBlock.body, raiseload=True))
                if not include_previous:
                    stmt = stmt.options(defer(PromptBlock.previous, raiseload=True))
                if include_all_owned and (agent_name is not None or owner_agent_id is not None):
                    raise ValueError("include_all_owned cannot be combined with agent filters")
                if not include_all_owned:
                    ownership_predicate = (
                        PromptBlock.owner_agent_id.is_(None)
                        if owner_agent_id is None
                        else or_(PromptBlock.owner_agent_id.is_(None), PromptBlock.owner_agent_id == owner_agent_id)
                    )
                    stmt = stmt.where(ownership_predicate)
                if agent_name is not None:
                    shared_target = and_(
                        PromptBlock.owner_agent_id.is_(None),
                        or_(PromptBlock.agents == [], PromptBlock.agents.contains([agent_name])),
                    )
                    if owner_agent_id is None:
                        stmt = stmt.where(shared_target)
                    else:
                        stmt = stmt.where(or_(shared_target, PromptBlock.owner_agent_id == owner_agent_id))
                result = await scoped_session.execute(stmt)
                return [
                    self._prompt_block_to_data(row, include_body=include_body, include_previous=include_previous)
                    for row in result.scalars().all()
                ]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list prompt blocks for agent_name={agent_name!r}: {e}")
            raise

    async def update_prompt_block(
        self,
        name: str,
        updates: dict[str, Any],
        *,
        owner_agent_id: str | None = None,
        expected_revision: int | None = None,
        require_revision_on_update: bool = False,
    ) -> PromptBlockData | None:
        """Update a block row. ``None`` means the row does not exist.

        A revision mismatch raises ``PromptRevisionConflict`` carrying the
        actual current revision instead of forcing callers to re-fetch.
        """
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
            "available": "available",
        }
        try:
            async with self.async_session_factory() as session:
                stmt = select(PromptBlock).where(PromptBlock.name == name, PromptBlock.is_active.is_(True))
                if owner_agent_id is None:
                    stmt = stmt.where(PromptBlock.owner_agent_id.is_(None))
                else:
                    stmt = stmt.where(PromptBlock.owner_agent_id == owner_agent_id)
                result = await session.execute(stmt.with_for_update())
                db_block = result.scalar_one_or_none()
                if db_block is None:
                    return None
                if (require_revision_on_update and expected_revision is None) or (
                    expected_revision is not None and typing_cast(int, db_block.revision) != expected_revision
                ):
                    raise PromptRevisionConflict(
                        resource_id=name,
                        current_revision=db_block.revision,
                        last_updated=db_block.updated_at,
                        updated_by=db_block.created_by_user_id,
                    )
                db_block.previous = self._prompt_block_previous_payload(db_block)
                for key, value in updates.items():
                    column = column_updates.get(key)
                    if column is not None:
                        setattr(db_block, column, value)
                db_block.updated_at = utc_now_naive()
                db_block.revision += 1
                await session.commit()
                return self._prompt_block_to_data(db_block)
        except PromptRevisionConflict:
            raise
        except SQLAlchemyError as e:
            logger.error(f"Failed to update prompt block {name!r}: {e}")
            raise

    async def delete_prompt_block(
        self,
        name: str,
        *,
        owner_agent_id: str | None = None,
        expected_revision: int,
    ) -> bool:
        """Soft-delete a block row. ``False`` means the row does not exist.

        A revision mismatch raises ``PromptRevisionConflict``. Prompt configs
        that still select the block — tenant defaults and per-user overrides
        alike — are re-checked inside the transaction and raise
        ``PromptBlockReferenced``, so a concurrent publish cannot commit a
        composition referencing the deleted block.
        """
        try:
            async with self.async_session_factory() as session:
                stmt = select(PromptBlock).where(PromptBlock.name == name, PromptBlock.is_active.is_(True))
                if owner_agent_id is None:
                    stmt = stmt.where(PromptBlock.owner_agent_id.is_(None))
                else:
                    stmt = stmt.where(PromptBlock.owner_agent_id == owner_agent_id)
                result = await session.execute(stmt.with_for_update())
                db_block = result.scalar_one_or_none()
                if db_block is None:
                    return False
                if typing_cast(int, db_block.revision) != expected_revision:
                    raise PromptRevisionConflict(
                        resource_id=name,
                        current_revision=db_block.revision,
                        last_updated=db_block.updated_at,
                        updated_by=db_block.created_by_user_id,
                    )
                references_result = await session.execute(
                    select(PromptConfig.agent_id)
                    .distinct()
                    .where(PromptConfig.block_ids.contains([name]))
                    .where(PromptConfig.agent_id == owner_agent_id if owner_agent_id is not None else true())
                )
                references = sorted(references_result.scalars().all())
                if references:
                    raise PromptBlockReferenced(block_name=name, agent_ids=references)
                db_block.is_active = False
                db_block.available = False
                db_block.updated_at = utc_now_naive()
                await session.commit()
                return True
        except (PromptRevisionConflict, PromptBlockReferenced):
            raise
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete prompt block {name!r}: {e}")
            raise

    # Access control operations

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
            is_active=db_conversation.is_active,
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
            block_ids=list(db_config.block_ids),
            custom_instructions=db_config.custom_instructions,
            configuration_source=db_config.configuration_source,
            revision=db_config.revision,
            created_by_user_id=db_config.created_by_user_id,
            created_at=db_config.created_at,
            updated_at=db_config.updated_at,
        )

    def _prompt_block_to_data(
        self, db_block: PromptBlock, *, include_body: bool = True, include_previous: bool = True
    ) -> PromptBlockData:
        return PromptBlockData(
            id=str(db_block.id),
            name=db_block.name,
            description=db_block.description,
            message=db_block.message,
            type=db_block.block_type,
            mode=db_block.mode,
            scope=db_block.scope,
            tags=list(db_block.tags),
            order=db_block.order_index,
            ttl=db_block.ttl,
            agents=list(db_block.agents),
            owner_agent_id=db_block.owner_agent_id,
            owner_scope=db_block.owner_scope,
            body=db_block.body if include_body else None,
            previous=dict(db_block.previous) if include_previous and db_block.previous is not None else None,
            available=db_block.available,
            revision=db_block.revision,
            created_by_user_id=db_block.created_by_user_id,
            created_at=db_block.created_at,
            updated_at=db_block.updated_at,
        )

    @staticmethod
    def _prompt_block_previous_payload(db_block: PromptBlock) -> dict[str, Any]:
        return {
            "description": db_block.description,
            "message": db_block.message,
            "type": db_block.block_type,
            "mode": db_block.mode,
            "scope": db_block.scope,
            "tags": list(db_block.tags),
            "order": db_block.order_index,
            "ttl": db_block.ttl,
            "agents": list(db_block.agents),
            "body": db_block.body,
            "available": db_block.available,
        }

    # Wiki page operations

    # Memory operations

    async def get_memory(
        self, owner_user_id: str, memory_id: str, *, scope_partition_key: str | None = None
    ) -> MemoryData | None:
        """Get an active memory by id."""
        try:
            async with self.async_session_factory() as session:
                memory_uuid = uuid.UUID(memory_id)
                stmt = select(Memory).where(
                    Memory.owner_user_id == owner_user_id,
                    Memory.id == memory_uuid,
                    Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                    Memory.deleted_at.is_(None),
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                return self._memory_to_data(row) if row else None
        except SQLAlchemyError as e:
            _log_memory_db_error("get", e)
            raise

    async def get_memories(
        self,
        owner_user_id: str,
        memory_ids: Sequence[str],
        *,
        scope_partition_key: str | None = None,
    ) -> list[MemoryData]:
        """Bulk-load active, user-owned memory rows by id."""
        if not memory_ids:
            return []
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(Memory)
                    .prefix_with("/* memory_target_preload */")
                    .where(
                        Memory.owner_user_id == owner_user_id,
                        Memory.id.in_([uuid.UUID(memory_id) for memory_id in memory_ids]),
                        Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                        Memory.deleted_at.is_(None),
                    )
                    .order_by(Memory.id)
                )
                result = await session.execute(stmt)
                return [self._memory_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            _log_memory_db_error("get_many", e)
            raise

    @staticmethod
    async def _write_memory_embeddings(
        session: AsyncSession,
        owner_user_id: str,
        writes: Sequence[tuple[Memory, list[float] | None, str | None]],
    ) -> None:
        """Set or clear memory embeddings in one statement in the same session.

        Vectors are written as pgvector text literals cast with
        ``CAST(... AS vector)`` — the codebase has no SQLAlchemy vector type, so
        all vector I/O goes through raw casts (mirrors ``pgvector_db``).
        """
        if not writes:
            return
        payload = [
            {
                "memory_id": str(memory.id),
                "embedding": vector_literal(embedding) if embedding is not None else None,
                "embedding_model": embedding_model,
            }
            for memory, embedding, embedding_model in writes
        ]
        await session.execute(
            text("""
                /* memory_embedding_batch */
                WITH payload AS (
                    SELECT memory_id, embedding, embedding_model
                    FROM jsonb_to_recordset(CAST(:payload AS jsonb)) AS item(
                        memory_id text,
                        embedding text,
                        embedding_model text
                    )
                )
                UPDATE memories AS memory
                SET content_embedding = CASE
                    WHEN payload.embedding IS NULL THEN NULL
                    ELSE CAST(payload.embedding AS vector)
                END,
                    content_embedding_model = payload.embedding_model
                FROM payload
                WHERE memory.id = CAST(payload.memory_id AS uuid)
                  AND memory.owner_user_id = :owner_user_id
                """),
            {"owner_user_id": owner_user_id, "payload": json.dumps(payload)},
        )
        # The vector uses a raw pgvector cast, so SQLAlchemy does not synchronize
        # the ORM row automatically. Keep returned MemoryData aligned with the
        # value committed by the statement above (sessions do not expire on
        # commit).
        for memory, _embedding, embedding_model in writes:
            set_committed_value(memory, "content_embedding_model", embedding_model)

    @staticmethod
    async def _lock_core_memory_budget(
        session: AsyncSession,
        owner_user_id: str,
        scope_partition_key: str | None,
    ) -> None:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"memory-core-budget:{owner_user_id}:{scope_partition_key or ''}"},
        )

    @staticmethod
    async def _lock_archival_scopes(
        session: AsyncSession,
        owner_user_id: str,
        scopes: Sequence[tuple[str, str | None]],
        scope_partition_key: str | None,
    ) -> None:
        for scope, agent_id in sorted(set(scopes), key=lambda item: (item[0], item[1] or "")):
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                {
                    "lock_key": (
                        f"memory-archival-dedup:{owner_user_id}:{scope_partition_key or ''}:{scope}:{agent_id or ''}"
                    )
                },
            )

    @staticmethod
    async def _validate_core_memory_scope_budget(
        session: AsyncSession,
        owner_user_id: str,
        *,
        scope: str,
        agent_id: str | None,
        max_chars: int,
        scope_partition_key: str | None,
        replacing_memory_id: str | None = None,
        replacement_content: str | None = None,
    ) -> None:
        agent_filter = Memory.agent_id.is_(None) if agent_id is None else Memory.agent_id == agent_id
        result = await session.execute(
            select(Memory.id, Memory.content).where(
                Memory.owner_user_id == owner_user_id,
                Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                Memory.scope == scope,
                agent_filter,
                Memory.kind == "core",
                Memory.deleted_at.is_(None),
            )
        )
        contents = [content for memory_id, content in result.all() if str(memory_id) != replacing_memory_id]
        if replacement_content is not None:
            contents.append(replacement_content)
        if memory_prompt_length(contents) > max_chars:
            raise MemoryBudgetExceeded(
                f"{scope} core memory budget of {max_chars} characters would be exceeded; "
                "delete or move an existing core memory to archival before adding this memory"
            )

    @staticmethod
    async def _find_memory_duplicates(
        session: AsyncSession,
        owner_user_id: str,
        candidates: Sequence[MemoryDuplicateKey],
        *,
        scope_partition_key: str | None,
        excluded_ids: frozenset[str] = frozenset(),
    ) -> dict[MemoryDuplicateKey, Memory]:
        """Lock and return the active rows that exactly match each candidate key.

        An archival row matches only while unexpired, with the same expiry and the same embedding model, so a
        repeated fact never borrows another lifetime or a vector from a different model.
        """
        if not candidates:
            return {}
        now = utc_now_naive()
        predicates = []
        for scope, agent_id, kind, content, valid_until, embedding_model in candidates:
            conditions = [
                Memory.scope == scope,
                Memory.agent_id.is_(None) if agent_id is None else Memory.agent_id == agent_id,
                Memory.kind == kind,
                Memory.content == content,
            ]
            if kind == "archival":
                conditions.extend(
                    [
                        Memory.valid_until.is_not_distinct_from(valid_until),
                        or_(Memory.valid_until.is_(None), Memory.valid_until > now),
                        Memory.content_embedding.is_not(None),
                        Memory.content_embedding_model == embedding_model,
                    ]
                )
            predicates.append(and_(*conditions))
        stmt = (
            select(Memory)
            .prefix_with("/* memory_duplicate_preload */")
            .where(
                Memory.owner_user_id == owner_user_id,
                Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                Memory.deleted_at.is_(None),
                or_(*predicates),
            )
            .order_by(Memory.id)
            .with_for_update()
        )
        if excluded_ids:
            stmt = stmt.where(Memory.id.not_in([uuid.UUID(memory_id) for memory_id in excluded_ids]))
        result = await session.execute(stmt)
        duplicates: dict[MemoryDuplicateKey, Memory] = {}
        for row in result.scalars().all():
            key = _memory_duplicate_key(
                typing_cast(str, row.scope),
                row.agent_id,
                typing_cast(str, row.kind),
                typing_cast(str, row.content),
                row.valid_until,
                row.content_embedding_model,
            )
            duplicates.setdefault(key, row)
        return duplicates

    @staticmethod
    async def _validate_shorthand_uniqueness(
        session: AsyncSession,
        owner_user_id: str,
        writes: Sequence[tuple[int | None, str | None, str, str | None, str]],
        *,
        scope_partition_key: str | None,
        released_ids: frozenset[str] = frozenset(),
    ) -> None:
        """Keep at most one active ``Shorthand:`` row per term, and per meaning, in each owner/scope/agent.

        ``writes`` are ``(operation_index, memory_id, scope, agent_id, final_content)`` for every added or
        rewritten row; ``released_ids`` are rows this write deletes. Callers hold the core-memory advisory
        lock, so concurrent writers serialize on this check.
        """
        shorthand_writes = [
            (index, memory_id, scope, agent_id, content, parsed)
            for index, memory_id, scope, agent_id, content in writes
            if (parsed := shorthand_terms(content, operation_index=index)) is not None
        ]
        if not shorthand_writes:
            return
        scope_keys = {(scope, agent_id) for _index, _id, scope, agent_id, _content, _terms in shorthand_writes}
        result = await session.execute(
            select(Memory.id, Memory.scope, Memory.agent_id, Memory.content).where(
                Memory.owner_user_id == owner_user_id,
                Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                Memory.deleted_at.is_(None),
                Memory.content.startswith(SHORTHAND_MEMORY_PREFIX, autoescape=True),
                or_(
                    *(
                        and_(
                            Memory.scope == scope,
                            Memory.agent_id.is_(None) if agent_id is None else Memory.agent_id == agent_id,
                        )
                        for scope, agent_id in scope_keys
                    )
                ),
            )
        )
        rewritten_ids = {memory_id for _index, memory_id, *_rest in writes if memory_id is not None}
        final_rows: dict[str, tuple[str, str | None, str, tuple[frozenset[str], str]]] = {}
        for memory_id, scope, agent_id, content in result.all():
            key = str(memory_id)
            if key in released_ids or key in rewritten_ids:
                continue
            parsed = shorthand_terms(content)
            if parsed is not None:
                final_rows[key] = (scope, agent_id, content, parsed)
        for index, memory_id, scope, agent_id, content, parsed in shorthand_writes:
            terms, meaning = parsed
            for other_key, (other_scope, other_agent_id, other_content, other_parsed) in final_rows.items():
                if (other_scope, other_agent_id) != (scope, agent_id) or other_content == content:
                    continue
                other_terms, other_meaning = other_parsed
                shared = sorted(terms & other_terms)
                if not shared and meaning != other_meaning:
                    continue
                existing = (
                    f"as id={other_key}; pass memory_id to update it"
                    if not other_key.startswith("operation:")
                    else f"in {other_key.replace(':', ' ')} of this batch"
                )
                subject = f"shorthand for '{shared[0]}'" if shared else "a shorthand row with this meaning"
                raise ShorthandMemoryError(f"{subject} already exists {existing}", operation_index=index)
            final_rows[memory_id if memory_id is not None else f"operation:{index}"] = (
                scope,
                agent_id,
                content,
                parsed,
            )

    async def create_memory(
        self,
        owner_user_id: str,
        scope: str,
        agent_id: str | None,
        kind: str,
        content: str,
        *,
        content_embedding: list[float] | None = None,
        content_embedding_model: str | None = None,
        source_conversation_id: str | None = None,
        valid_until: datetime | None = None,
        scope_partition_key: str | None = None,
    ) -> MemoryCreateResult:
        """Create a memory row, or resolve to the exact active duplicate it repeats."""
        if (content_embedding is None) != (content_embedding_model is None):
            raise ValueError("memory embedding and model must be written or cleared together")
        if kind == "archival" and content_embedding is None:
            raise ValueError("archival memory writes must carry embedding provenance")
        try:
            async with self.async_session_factory() as session:
                is_shorthand = shorthand_terms(content) is not None
                if kind == "core" or is_shorthand:
                    await self._lock_core_memory_budget(session, owner_user_id, scope_partition_key)
                if kind == "archival":
                    await self._lock_archival_scopes(session, owner_user_id, [(scope, agent_id)], scope_partition_key)
                now = utc_now_naive()
                key = _memory_duplicate_key(scope, agent_id, kind, content, valid_until, content_embedding_model)
                duplicate = (
                    await self._find_memory_duplicates(
                        session,
                        owner_user_id,
                        [key],
                        scope_partition_key=scope_partition_key,
                    )
                ).get(key)
                if duplicate is not None:
                    # A repeated core fact refreshes recency and provenance; a repeated archival fact keeps the
                    # source and lifetime it was first saved with.
                    if kind == "core":
                        duplicate.updated_at = now
                        if source_conversation_id is not None:
                            duplicate.source_conversation_id = source_conversation_id
                    await session.commit()
                    return MemoryCreateResult(memory=self._memory_to_data(duplicate), outcome="unchanged_duplicate")
                if kind == "core":
                    await self._validate_core_memory_scope_budget(
                        session,
                        owner_user_id,
                        scope=scope,
                        agent_id=agent_id,
                        max_chars=CORE_MEMORY_SCOPE_MAX_CHARS,
                        scope_partition_key=scope_partition_key,
                        replacement_content=content,
                    )
                if is_shorthand:
                    await self._validate_shorthand_uniqueness(
                        session,
                        owner_user_id,
                        [(None, None, scope, agent_id, content)],
                        scope_partition_key=scope_partition_key,
                    )
                row = Memory(
                    owner_user_id=owner_user_id,
                    scope=scope,
                    agent_id=agent_id,
                    kind=kind,
                    content=content,
                    source_conversation_id=source_conversation_id,
                    scope_partition_key=scope_partition_key,
                    valid_until=valid_until,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                if content_embedding is not None:
                    assert content_embedding_model is not None
                    await session.flush()
                    await self._write_memory_embeddings(
                        session,
                        owner_user_id,
                        [(row, content_embedding, content_embedding_model)],
                    )
                await session.commit()
                return MemoryCreateResult(memory=self._memory_to_data(row), outcome="created")
        except SQLAlchemyError as e:
            _log_memory_db_error("create", e)
            raise

    async def update_memory(
        self,
        owner_user_id: str,
        memory_id: str,
        *,
        content: str | None = None,
        kind: str | None = None,
        content_embedding: list[float] | None = None,
        content_embedding_model: str | None = None,
        source_conversation_id: str | None = None,
        valid_until: datetime | None = None,
        set_valid_until: bool = False,
        scope_partition_key: str | None = None,
        expected_updated_at: datetime | None = None,
        requesting_agent_id: str | None = None,
        enforce_agent_scope: bool = False,
    ) -> MemoryData | None:
        """Update an active memory by id, rewriting its ``content_embedding``."""
        if (content_embedding is None) != (content_embedding_model is None):
            raise ValueError("memory embedding and model must be written or cleared together")
        try:
            async with self.async_session_factory() as session:
                memory_uuid = uuid.UUID(memory_id)
                probe = (
                    await session.execute(
                        select(Memory.kind, Memory.scope, Memory.agent_id).where(
                            Memory.owner_user_id == owner_user_id,
                            Memory.id == memory_uuid,
                            Memory.deleted_at.is_(None),
                        )
                    )
                ).one_or_none()
                if probe is None:
                    return None
                row_kind, row_scope, row_agent_id = probe
                # Exact-duplicate lookups and every archival mutation for the
                # same scope share this lock. The service validates update
                # scope/agent inputs before reaching the batch path.
                await self._lock_archival_scopes(
                    session, owner_user_id, [(row_scope, row_agent_id)], scope_partition_key
                )
                rewrites_shorthand = content is not None and shorthand_terms(content) is not None
                if row_kind == "core" or kind == "core" or rewrites_shorthand:
                    await self._lock_core_memory_budget(session, owner_user_id, scope_partition_key)
                stmt = (
                    select(Memory)
                    .where(
                        Memory.owner_user_id == owner_user_id,
                        Memory.id == memory_uuid,
                        Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                        Memory.deleted_at.is_(None),
                    )
                    .with_for_update()
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                if not row:
                    return None

                if (
                    enforce_agent_scope
                    and typing_cast(str, row.scope) == "agent"
                    and typing_cast(str | None, row.agent_id) != requesting_agent_id
                ):
                    return None
                if expected_updated_at is not None and typing_cast(datetime, row.updated_at) != expected_updated_at:
                    raise MemoryContentConflict("Memory changed. Recall it again before retrying.")

                now = utc_now_naive()
                final_kind_for_write = kind if kind is not None else typing_cast(str, row.kind)
                if (
                    final_kind_for_write == "archival"
                    and (content is not None or kind is not None)
                    and content_embedding_model is None
                ):
                    raise ValueError("archival memory writes must carry embedding provenance")
                row_kind = typing_cast(str, row.kind)
                if row_kind == "core" or kind == "core":
                    final_kind = kind if kind is not None else row_kind
                    if final_kind == "core":
                        final_content = content if content is not None else row.content
                        key = _memory_duplicate_key(
                            typing_cast(str, row.scope), row.agent_id, "core", final_content, None, None
                        )
                        duplicate = (
                            await self._find_memory_duplicates(
                                session,
                                owner_user_id,
                                [key],
                                scope_partition_key=scope_partition_key,
                                excluded_ids=frozenset({str(row.id)}),
                            )
                        ).get(key)
                        if duplicate is not None:
                            duplicate.deleted_at = now
                            duplicate.updated_at = now
                        await self._validate_core_memory_scope_budget(
                            session,
                            owner_user_id,
                            scope=row.scope,
                            agent_id=row.agent_id,
                            max_chars=CORE_MEMORY_SCOPE_MAX_CHARS,
                            scope_partition_key=scope_partition_key,
                            replacing_memory_id=str(row.id),
                            replacement_content=final_content,
                        )
                if rewrites_shorthand:
                    assert content is not None
                    await self._validate_shorthand_uniqueness(
                        session,
                        owner_user_id,
                        [(None, str(row.id), typing_cast(str, row.scope), row.agent_id, content)],
                        scope_partition_key=scope_partition_key,
                    )

                if content is not None:
                    row.content = content
                if kind is not None:
                    row.kind = kind
                if source_conversation_id is not None:
                    row.source_conversation_id = source_conversation_id
                if set_valid_until:
                    row.valid_until = valid_until
                row.updated_at = now
                await session.flush()
                if content is not None or kind is not None:
                    await self._write_memory_embeddings(
                        session,
                        owner_user_id,
                        [(row, content_embedding, content_embedding_model)],
                    )
                await session.commit()
                return self._memory_to_data(row)
        except SQLAlchemyError as e:
            _log_memory_db_error("update", e)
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
        scope_partition_key: str | None = None,
    ) -> list[MemoryData]:
        """List active memories for a user, optionally filtered by scope/kind."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(Memory).where(
                    Memory.owner_user_id == owner_user_id,
                    Memory.deleted_at.is_(None),
                    or_(Memory.valid_until.is_(None), Memory.valid_until > utc_now_naive()),
                    Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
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
                    desc(Memory.id),
                )
                if offset:
                    stmt = stmt.offset(offset)
                if limit is not None:
                    stmt = stmt.limit(limit)
                result = await session.execute(stmt)
                return [self._memory_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            _log_memory_db_error("list", e)
            raise

    async def count_memories(
        self,
        owner_user_id: str,
        *,
        scope: str | None = None,
        agent_id: str | None = None,
        kind: str | None = None,
        scope_partition_key: str | None = None,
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
                        or_(Memory.valid_until.is_(None), Memory.valid_until > utc_now_naive()),
                        Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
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
            _log_memory_db_error("count", e)
            raise

    async def delete_memory(
        self,
        owner_user_id: str,
        memory_id: str,
        *,
        requesting_agent_id: str | None = None,
        enforce_agent_scope: bool = False,
        scope_partition_key: str | None = None,
    ) -> MemoryData | None:
        """Soft-delete an active memory and return the row as it was forgotten, or None when none matched."""
        try:
            async with self.async_session_factory() as session:
                memory_uuid = uuid.UUID(memory_id)
                access_filters = [
                    Memory.owner_user_id == owner_user_id,
                    Memory.id == memory_uuid,
                    Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                    Memory.deleted_at.is_(None),
                ]
                if enforce_agent_scope:
                    access_filters.append(
                        or_(
                            Memory.scope == "user",
                            and_(Memory.scope == "agent", Memory.agent_id == requesting_agent_id),
                        )
                    )
                probe = (
                    await session.execute(select(Memory.scope, Memory.agent_id).where(*access_filters))
                ).one_or_none()
                if probe is None:
                    return None
                await self._lock_archival_scopes(session, owner_user_id, [probe], scope_partition_key)
                stmt = select(Memory).where(*access_filters).with_for_update()
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                if not row:
                    return None
                now = utc_now_naive()
                row.deleted_at = now
                row.updated_at = now
                await session.commit()
                return self._memory_to_data(row)
        except SQLAlchemyError as e:
            _log_memory_db_error("delete", e)
            raise

    async def apply_memory_operations(
        self,
        owner_user_id: str,
        operations: Sequence[MemoryMutationData],
        *,
        scope_partition_key: str | None = None,
        maintenance_claim: Any | None = None,
    ) -> list[MemoryData]:
        """Apply memory row mutations in one transaction; an add reuses only an exact active duplicate."""
        try:
            async with self.async_session_factory() as session, session.begin():
                if any(
                    (operation.content_embedding is None) != (operation.content_embedding_model is None)
                    for operation in operations
                ):
                    raise ValueError("memory embedding and model must be written or cleared together")
                if any(
                    operation.action == "add" and operation.kind == "archival" and operation.content_embedding is None
                    for operation in operations
                ):
                    raise ValueError("archival memory writes must carry embedding provenance")
                archival_write_models = {
                    operation.content_embedding_model
                    for operation in operations
                    if operation.action in {"add", "update"}
                    and operation.content_embedding is not None
                    and operation.content_embedding_model is not None
                }
                if len(archival_write_models) > 1:
                    raise ValueError("one memory batch cannot mix embedding models")
                # Exact-duplicate lookups and every archival write in a scope take
                # the same advisory lock, so concurrent writers of one new fact
                # resolve to one row.
                archival_write_scopes = [
                    (operation.scope, operation.agent_id)
                    for operation in operations
                    if operation.action in {"update", "delete"} or operation.kind == "archival"
                ]
                if archival_write_scopes:
                    await self._lock_archival_scopes(session, owner_user_id, archival_write_scopes, scope_partition_key)
                if any(
                    operation.kind == "core"
                    or operation.action in {"update", "delete"}
                    or (operation.content is not None and operation.content.startswith(SHORTHAND_MEMORY_PREFIX))
                    for operation in operations
                ):
                    await self._lock_core_memory_budget(session, owner_user_id, scope_partition_key)
                target_ids = [
                    uuid.UUID(operation.id)
                    for operation in operations
                    if operation.action in {"update", "delete"} and operation.id is not None
                ]
                touched_ids = {str(target_id) for target_id in target_ids}
                existing_by_id: dict[str, Memory] = {}
                if target_ids:
                    stmt = (
                        select(Memory)
                        .prefix_with("/* memory_target_lock */")
                        .where(
                            Memory.owner_user_id == owner_user_id,
                            Memory.id.in_(target_ids),
                            Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                            Memory.deleted_at.is_(None),
                        )
                        # Deterministic lock-acquisition order: concurrent same-user
                        # consolidations that touch overlapping rows would otherwise
                        # take FOR UPDATE locks in arbitrary order and risk a
                        # Postgres deadlock (which aborts the whole cycle).
                        .order_by(Memory.id)
                        .with_for_update()
                    )
                    result = await session.execute(stmt)
                    existing_by_id = {str(row.id): row for row in result.scalars().all()}
                    missing_ids = {str(target_id) for target_id in target_ids if str(target_id) not in existing_by_id}
                    if missing_ids:
                        raise ValueError(f"memory operation target not found: {', '.join(sorted(missing_ids))}")

                add_keys = [
                    _memory_duplicate_key(
                        operation.scope,
                        operation.agent_id,
                        operation.kind,
                        operation.content,
                        operation.valid_until,
                        operation.content_embedding_model,
                    )
                    for operation in operations
                    if operation.action == "add" and operation.kind is not None and operation.content is not None
                ]
                core_adds = [key for key in add_keys if key[2] == "core"]
                core_updates = []
                for operation in operations:
                    if operation.action != "update" or operation.id is None:
                        continue
                    row = existing_by_id[operation.id]
                    final_kind = operation.kind if operation.kind is not None else typing_cast(str, row.kind)
                    if final_kind == "core":
                        final_content = operation.content if operation.content is not None else row.content
                        core_updates.append(
                            _memory_duplicate_key(
                                typing_cast(str, row.scope), row.agent_id, "core", final_content, None, None
                            )
                        )
                    elif (operation.content is not None or operation.kind is not None) and (
                        operation.content_embedding is None or operation.content_embedding_model is None
                    ):
                        raise ValueError("archival memory writes must carry embedding provenance")
                if len(core_updates) != len(set(core_updates)):
                    raise ValueError("multiple core updates would produce identical memory rows")
                if set(core_adds).intersection(core_updates):
                    raise ValueError("core add and update would produce identical memory rows")
                duplicates = await self._find_memory_duplicates(
                    session,
                    owner_user_id,
                    [*add_keys, *core_updates],
                    scope_partition_key=scope_partition_key,
                    excluded_ids=frozenset(touched_ids),
                )
                shorthand_writes: list[tuple[int | None, str | None, str, str | None, str]] = []
                for index, operation in enumerate(operations):
                    if operation.content is None:
                        continue
                    if operation.action == "add":
                        shorthand_writes.append((index, None, operation.scope, operation.agent_id, operation.content))
                    elif operation.action == "update" and operation.id is not None:
                        target = existing_by_id[operation.id]
                        shorthand_writes.append(
                            (
                                index,
                                operation.id,
                                typing_cast(str, target.scope),
                                target.agent_id,
                                operation.content,
                            )
                        )
                await self._validate_shorthand_uniqueness(
                    session,
                    owner_user_id,
                    shorthand_writes,
                    scope_partition_key=scope_partition_key,
                    released_ids=frozenset(
                        operation.id
                        for operation in operations
                        if operation.action == "delete" and operation.id is not None
                    ),
                )
                now = utc_now_naive()
                result_rows: list[Memory] = []
                # Rows this batch inserts, so an exact duplicate later in the batch shares one row.
                new_rows: dict[MemoryDuplicateKey, Memory] = {}
                # (row, final-state embedding) to write once ids exist after flush.
                # Adds only enqueue when they carry a vector (archival); updates
                # always enqueue so the stored vector tracks the new state
                # (set for archival, cleared for core / archival→core).
                embedding_writes: list[tuple[Memory, list[float] | None, str | None]] = []
                for operation in operations:
                    if operation.action == "add":
                        if operation.kind is None or operation.content is None:
                            raise ValueError("add memory operation requires kind and content")
                        key = _memory_duplicate_key(
                            operation.scope,
                            operation.agent_id,
                            operation.kind,
                            operation.content,
                            operation.valid_until,
                            operation.content_embedding_model,
                        )
                        duplicate = duplicates.get(key) or new_rows.get(key)
                        if duplicate is not None:
                            if operation.kind == "core":
                                duplicate.updated_at = now
                                if operation.source_conversation_id is not None:
                                    duplicate.source_conversation_id = operation.source_conversation_id
                            result_rows.append(duplicate)
                            continue
                        row = Memory(
                            id=uuid.uuid4(),
                            owner_user_id=owner_user_id,
                            scope=operation.scope,
                            agent_id=operation.agent_id,
                            kind=operation.kind,
                            content=operation.content,
                            source_conversation_id=operation.source_conversation_id,
                            scope_partition_key=scope_partition_key,
                            valid_until=operation.valid_until,
                            created_at=now,
                            updated_at=now,
                        )
                        result_rows.append(row)
                        new_rows[key] = row
                        if operation.content_embedding is not None:
                            embedding_writes.append(
                                (row, operation.content_embedding, operation.content_embedding_model)
                            )
                    elif operation.action == "update":
                        if operation.id is None:
                            raise ValueError("update memory operation requires id")
                        row = existing_by_id[operation.id]
                        final_kind = operation.kind if operation.kind is not None else typing_cast(str, row.kind)
                        if final_kind == "core":
                            final_content = operation.content if operation.content is not None else row.content
                            key = _memory_duplicate_key(
                                typing_cast(str, row.scope), row.agent_id, "core", final_content, None, None
                            )
                            duplicate = duplicates.get(key)
                            if duplicate is not None:
                                duplicate.deleted_at = now
                                duplicate.updated_at = now
                        if operation.content is not None:
                            row.content = operation.content
                        if operation.kind is not None:
                            row.kind = operation.kind
                        if operation.source_conversation_id is not None:
                            row.source_conversation_id = operation.source_conversation_id
                        if operation.set_valid_until:
                            row.valid_until = operation.valid_until
                        row.updated_at = now
                        result_rows.append(row)
                        if operation.content is not None or operation.kind is not None:
                            embedding_writes.append(
                                (row, operation.content_embedding, operation.content_embedding_model)
                            )
                    elif operation.action == "delete":
                        if operation.id is None:
                            raise ValueError("delete memory operation requires id")
                        row = existing_by_id[operation.id]
                        row.deleted_at = now
                        row.updated_at = now
                    else:
                        raise ValueError(f"unknown memory operation action {operation.action!r}")

                if new_rows:
                    # One INSERT for every new row, however many adds the batch carries.
                    await session.execute(
                        pg_insert(Memory).values(
                            [
                                {
                                    "id": row.id,
                                    "owner_user_id": row.owner_user_id,
                                    "scope": row.scope,
                                    "agent_id": row.agent_id,
                                    "kind": row.kind,
                                    "content": row.content,
                                    "source_conversation_id": row.source_conversation_id,
                                    "scope_partition_key": row.scope_partition_key,
                                    "valid_until": row.valid_until,
                                    "created_at": row.created_at,
                                    "updated_at": row.updated_at,
                                }
                                for row in new_rows.values()
                            ]
                        )
                    )
                await session.flush()
                core_scope_keys: set[tuple[str, str | None]] = set()
                for operation in operations:
                    if operation.action == "add":
                        if operation.kind == "core":
                            core_scope_keys.add((operation.scope, operation.agent_id))
                        continue
                    assert operation.id is not None
                    existing = existing_by_id[operation.id]
                    existing_kind = typing_cast(str, existing.kind)
                    if existing_kind == "core" or operation.kind == "core":
                        core_scope_keys.add((existing.scope, existing.agent_id))
                for scope, agent_id in core_scope_keys:
                    await self._validate_core_memory_scope_budget(
                        session,
                        owner_user_id,
                        scope=scope,
                        agent_id=agent_id,
                        max_chars=CORE_MEMORY_SCOPE_MAX_CHARS,
                        scope_partition_key=scope_partition_key,
                    )
                await self._write_memory_embeddings(
                    session,
                    owner_user_id,
                    embedding_writes,
                )
                if maintenance_claim is not None:
                    from framework.memory.maintenance_progress import record_maintenance_application_in_session

                    await record_maintenance_application_in_session(session, maintenance_claim, outcome="updated")
                return [self._memory_to_data(row) for row in result_rows]
        except ValueError:
            raise
        except SQLAlchemyError as e:
            _log_memory_db_error("apply_operations", e)
            raise

    def _memory_to_data(self, row: Memory) -> MemoryData:
        return MemoryData(
            id=str(row.id),
            owner_user_id=row.owner_user_id,
            scope=row.scope,
            agent_id=row.agent_id,
            kind=row.kind,
            content=row.content,
            source_conversation_id=row.source_conversation_id,
            scope_partition_key=row.scope_partition_key,
            valid_until=row.valid_until,
            content_embedding_model=row.content_embedding_model,
            created_at=row.created_at,
            updated_at=row.updated_at,
            deleted_at=row.deleted_at,
        )

    async def has_recallable_archival_memories(
        self,
        user_id: str,
        *,
        agent_id: str | None = None,
        scope_partition_key: str | None = None,
    ) -> bool:
        """Whether ``user_id`` has any active archival memory in the user scope or ``agent_id``'s agent scope."""
        try:
            async with self.async_session_factory() as session:
                user_scope = Memory.scope == "user"
                if agent_id is not None:
                    scope_filter = or_(user_scope, and_(Memory.scope == "agent", Memory.agent_id == agent_id))
                else:
                    scope_filter = user_scope
                presence_stmt = (
                    select(Memory.id)
                    .where(
                        Memory.owner_user_id == user_id,
                        Memory.kind == "archival",
                        Memory.scope_partition_key.is_not_distinct_from(scope_partition_key),
                        Memory.deleted_at.is_(None),
                        or_(Memory.valid_until.is_(None), Memory.valid_until > utc_now_naive()),
                        scope_filter,
                    )
                    .limit(1)
                )
                return (await session.execute(presence_stmt)).first() is not None
        except SQLAlchemyError as e:
            _log_memory_db_error("recall_presence", e)
            raise

    async def recall_archival_memories(
        self,
        user_id: str,
        query: str,
        *,
        agent_id: str | None = None,
        limit: int,
        min_score: float,
        query_embedding: list[float] | None = None,
        query_embedding_model: str | None = None,
        scope_partition_key: str | None = None,
    ) -> ArchivalRecall:
        """Rank archival memories for ``user_id`` by hybrid (vector + FTS) recall.

        ``limit`` is required and must be a positive integer; callers own their
        public caps at the API/tool boundary.

        With a non-empty ``query`` and an embedding plus its exact model, the
        semantic (cosine, ``min_score``-floored) and keyword (FTS) branches are
        fused via RRF (``search="hybrid"``). Without an embedding, or when the
        semantic branch fails, only the keyword branch runs
        (``search="keyword_only"``). An empty/whitespace query returns the keyword
        "view all" ordering alone (``search="list"``).
        """
        if limit <= 0:
            raise ValueError(f"recall_archival_memories: limit must be a positive integer, got {limit}")
        # Each branch fetches a wider candidate pool than ``limit`` so fusion can
        # rerank across them before truncating (mirrors KB hybrid search).
        candidate_multiplier = 4
        search_text = query.strip()
        hybrid = bool(search_text) and query_embedding is not None and query_embedding_model is not None
        candidate_limit = limit * candidate_multiplier if hybrid else limit
        try:
            async with self.async_session_factory() as session:

                def _rows_to_matches(rows) -> list[ArchivalRecallMatch]:
                    return [
                        ArchivalRecallMatch(
                            id=row["id"],
                            scope=row["scope"],
                            agent_id=row["agent_id"],
                            kind=row["kind"],
                            content=row["content"],
                            # The branch SQL always projects a concrete score
                            # (1.0 for empty query, ts_rank or cosine otherwise);
                            # a NULL here means the query regressed — fail, don't
                            # silently coerce to 0.0.
                            score=float(row["score"]),
                            updated_at=row["updated_at"],
                            source_conversation_id=row["source_conversation_id"],
                            valid_until=row["valid_until"],
                        )
                        for row in rows
                    ]

                # Keyword branch always runs: it owns the empty-query ordering
                # and supplies the lexical side of fusion. No ``min_score`` floor
                # here — the floor lives on the semantic branch.
                keyword_result = await session.execute(
                    text(ARCHIVAL_RECALL_SQL),
                    {
                        "user_id": user_id,
                        "agent_id": agent_id,
                        "query": search_text,
                        "scope_partition_key": scope_partition_key,
                        "limit": candidate_limit,
                    },
                )
                keyword_matches = _rows_to_matches(keyword_result.mappings().all())

                if not search_text:
                    return ArchivalRecall(matches=keyword_matches, search="list")
                if not hybrid:
                    return ArchivalRecall(matches=keyword_matches, search="keyword_only")

                # The semantic branch is additive. A vector/index failure (broken
                # HNSW index, dimension drift, pgvector unavailable) must not sink
                # a recall the keyword branch already satisfied — log loudly so the
                # broken index is visible, then degrade to keyword-only results.
                try:
                    # Raise HNSW ef_search above pgvector's default (40) so the
                    # ANN traversal visits enough candidates that the highly
                    # selective scope post-filter (owner/scope/agent) doesn't drop
                    # the true per-user nearest rows as the tenant table grows.
                    # Floor to the candidate pool, cap at the shared max. SET LOCAL
                    # only survives inside a transaction: the session's autobegin
                    # transaction (opened by the keyword read above and never
                    # committed in this read path) carries it to the vector
                    # SELECT below.
                    effective_ef = min(max(HNSW_EF_SEARCH, candidate_limit), HNSW_EF_SEARCH_MAX)
                    await session.execute(text(f"SET LOCAL hnsw.ef_search = {effective_ef}"))
                    vector_result = await session.execute(
                        text(ARCHIVAL_VECTOR_SQL),
                        {
                            "user_id": user_id,
                            "agent_id": agent_id,
                            "query_embedding": vector_literal(query_embedding),
                            "embedding_model": query_embedding_model,
                            "scope_partition_key": scope_partition_key,
                            "min_score": min_score,
                            "limit": candidate_limit,
                        },
                    )
                except SQLAlchemyError as e:
                    _log_memory_db_error("recall_semantic_branch", e)
                    # The keyword pool is widened to ``limit * candidate_multiplier``
                    # for fusion; truncate to ``limit`` so the degrade path honors
                    # the caller's cap instead of leaking the candidate overshoot.
                    return ArchivalRecall(matches=keyword_matches[:limit], search="keyword_only")
                semantic_matches = _rows_to_matches(vector_result.mappings().all())

                return ArchivalRecall(
                    matches=fuse_archival_matches(semantic_matches, keyword_matches, limit=limit),
                    search="hybrid",
                )
        except SQLAlchemyError as e:
            _log_memory_db_error("recall", e)
            raise

    async def recall_core_memories(
        self,
        user_id: str,
        query: str,
        *,
        agent_id: str | None = None,
        scope_partition_key: str | None = None,
    ) -> CoreRecall:
        """Keyword-match core memories in the user scope plus ``agent_id``'s agent scope.

        Core rows carry no embeddings, so matching is FTS only. An empty/whitespace query returns every core memory.
        """
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    text(CORE_RECALL_SQL),
                    {
                        "user_id": user_id,
                        "agent_id": agent_id,
                        "query": query.strip(),
                        "scope_partition_key": scope_partition_key,
                    },
                )
                rows = result.mappings().all()
        except SQLAlchemyError as e:
            _log_memory_db_error("recall_core", e)
            raise
        return CoreRecall(
            matches=[
                ArchivalRecallMatch(
                    id=row["id"],
                    scope=row["scope"],
                    agent_id=row["agent_id"],
                    kind=row["kind"],
                    content=row["content"],
                    score=float(row["score"]),
                    updated_at=row["updated_at"],
                    source_conversation_id=row["source_conversation_id"],
                    valid_until=row["valid_until"],
                )
                for row in rows
                if row["matched"]
            ],
            stored=bool(rows),
        )

    async def select_archival_candidates(
        self,
        user_id: str,
        *,
        scope: str,
        agent_id: str | None,
        query_embedding: list[float],
        query_embedding_model: str,
        limit: int,
        scope_partition_key: str | None = None,
    ) -> list[MemoryData]:
        """Return the ``limit`` archival rows in one scope nearest ``query_embedding``."""
        if limit <= 0:
            raise ValueError(f"select_archival_candidates: limit must be a positive integer, got {limit}")
        try:
            async with self.async_session_factory() as session:
                # Pure-vector probe with no keyword backstop: raise HNSW ef_search
                # above pgvector's default (40) so the single-scope post-filter
                # doesn't drop the true nearest candidates at scale. Floor to the
                # LIMIT, cap at the shared max. SET LOCAL survives only inside a
                # transaction; the session's autobegin transaction (opened by this
                # SET LOCAL and never committed on this read path) carries it to
                # the SELECT below.
                effective_ef = min(max(HNSW_EF_SEARCH, limit), HNSW_EF_SEARCH_MAX)
                await session.execute(text(f"SET LOCAL hnsw.ef_search = {effective_ef}"))
                result = await session.execute(
                    text(ARCHIVAL_SCOPE_CANDIDATES_SQL),
                    {
                        "user_id": user_id,
                        "scope": scope,
                        "agent_id": agent_id,
                        "query_embedding": vector_literal(query_embedding),
                        "embedding_model": query_embedding_model,
                        "scope_partition_key": scope_partition_key,
                        "limit": limit,
                    },
                )
                return [
                    MemoryData(
                        id=row["id"],
                        owner_user_id=row["owner_user_id"],
                        scope=row["scope"],
                        agent_id=row["agent_id"],
                        kind=row["kind"],
                        content=row["content"],
                        source_conversation_id=row["source_conversation_id"],
                        scope_partition_key=row["scope_partition_key"],
                        valid_until=row["valid_until"],
                        content_embedding_model=row["content_embedding_model"],
                        created_at=row["created_at"],
                        updated_at=row["updated_at"],
                        deleted_at=row["deleted_at"],
                    )
                    for row in result.mappings().all()
                ]
        except SQLAlchemyError as e:
            logger.error(f"Failed to select archival candidates for {user_id}: {e}")
            raise
