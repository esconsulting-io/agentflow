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
from datetime import date, datetime, timezone
import json
from typing import Any, cast as typing_cast
import uuid

from sqlalchemy import (
    CursorResult,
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
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.exc import IntegrityError, InvalidRequestError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker as sessionmaker, create_async_engine
from sqlalchemy.orm.attributes import flag_modified

from framework.artifacts.json_contract import canonical_json_hash, json_values_equal
from framework.artifacts.specs import normalize_artifact_state
from framework.context.tool_context import EVALUATION_SERVICE_IDENTITY
from framework.database._agent_catalog_mixin import _AgentCatalogMixin
from framework.database._attachments_mixin import _AttachmentsMixin
from framework.database._catalog_mixin import _ContentCatalogMixin
from framework.database._conversation_list_predicates import (
    context_ref_filter_clause,
    feedback_filter,
    origin_type_filters,
)
from framework.database._conversation_pages_mixin import _ConversationPagesMixin
from framework.database._conversation_parts_mixin import _ConversationPartsMixin, _fence_root_turn
from framework.database._conversation_search_mixin import _ConversationSearchMixin
from framework.database._conversation_timeline_mixin import _ConversationTimelineMixin
from framework.database._grants_mixin import _GrantsMixin, conversation_grant_id
from framework.database._postgresql_helpers import (
    RECOVERABLE_FOREGROUND_STEP_SQL,
    _escape_like_pattern,
)
from framework.database._root_memory_checkpoint_source import (
    CHECKPOINT_SOURCE_ATTEMPTS,
    checkpoint_source_inputs_unverifiable,
    compaction_events,
    write_compaction_events,
)
from framework.database.agent_mapping import agent_model_to_config
from framework.database.asyncpg_dialect import pooled_asyncpg_url
from framework.database.base import (
    CONVERSATION_ATTENTION_PRIORITIES,
    CONVERSATION_ATTENTION_STATUSES,
    CONVERSATION_GRANT_ACCESS_LEVELS,
    CONVERSATION_GRANT_ACCESS_ORDER,
    CONVERSATION_OWNER_GRANT_SOURCE,
    CONVERSATION_PART_STATUSES,
    CONVERSATION_RUN_TERMINAL_STATUSES,
    CONVERSATION_TENANT_GRANTEE_ID,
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
    ConversationInboxCountsData,
    ConversationMarkerData,
    ConversationRunData,
    DatabaseConfig,
    GoalBackgroundTurnCountsData,
    asyncpg_pgbouncer_connect_args,
    dedupe_conversation_context_refs,
    validate_conversation_grant_source,
    validate_conversation_grant_values,
    validate_conversation_origin_type_filter,
    with_pgbouncer_dialect_args,
)
from framework.database.connection_metrics import install_connection_metrics
from framework.database.conversation_pages import ConversationPagePosition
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
    ConversationTopicAssignment,
    ConversationUserState,
    ForegroundApprovalCheckpoint,
    GoalRun,
    foreground_run_filter,
)
from framework.database.queue_claim import skip_locked_claim
from framework.exceptions import ArtifactActionEventLimitError, OptimisticLockError
from framework.execution_contract import EXECUTION_REQUEST_PART_TYPES, PENDING_EXECUTION_STATUSES
from framework.goals.conversation_markers import (
    ATTENTION_REMINDERS_METADATA_KEY,
    GOAL_MARKER_SOURCE_TYPE,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.models.approval_models import ApprovalStatus
from framework.services.child_notice_receipts import consume_receipts_in_session
from framework.streaming.conversation_stream_notifications import (
    notify_conversation_stream_changed,
    notify_conversation_streams_changed,
)
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import session_scope, write_scope
from framework.utils.json_types import JsonObject

logger = get_logger()


async def _fence_root_run(session: AsyncSession, run_id: str) -> None:
    # Deferred because connection.py imports this database implementation.
    from framework.services.conversation_root_turn_service import fence_current_root_run

    await fence_current_root_run(session, run_id)


def _bound_root_turn_generation(conversation_id: str) -> int | None:
    """Runs created inside a bound turn belong to its generation."""
    from framework.execution.root_turn_authority import current_root_turn

    lease = current_root_turn()
    if lease is None or lease.authority.conversation_id != conversation_id:
        return None
    return lease.authority.generation


class PostgreSQLDatabase(
    _AgentCatalogMixin,
    _AttachmentsMixin,
    _ContentCatalogMixin,
    _ConversationPartsMixin,
    _ConversationPagesMixin,
    _ConversationSearchMixin,
    _ConversationTimelineMixin,
    _GrantsMixin,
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
                    # Rows without last_message_at count unread against updated_at, the sidebar's ordering stamp.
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
        filters: list[Any] = [Conversation.live()]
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
            filters.append(feedback_filter(feedback))

        filters.extend(origin_type_filters(included_origin_types, exclude=False))

        if metadata_key:
            filters.append(Conversation.extra_metadata.op("?")(metadata_key))

        if metadata_contains:
            filters.append(Conversation.extra_metadata.contains(metadata_contains))

        if context_ref_filter:
            filters.append(context_ref_filter_clause(context_ref_filter))

        filters.extend(origin_type_filters(excluded_origin_types, exclude=True))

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
                summary = (await self._conversation_page_summaries(scoped, [conversation_id])).get(conversation_id)
                if summary is None:
                    return None
                latest_status, positive, negative, has_busy = summary
                return self._conversation_to_data(
                    db_conversation,
                    has_active_generation=has_busy,
                    latest_run_status=latest_status,
                    has_positive_feedback=positive,
                    has_negative_feedback=negative,
                    last_read_at=(await self._conversation_read_states(scoped, [conversation_id], user_id=user_id)).get(
                        conversation_id
                    ),
                    access_level=(
                        await self._conversation_access_levels(scoped, [conversation_id], user_id=user_id)
                    ).get(conversation_id),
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
                has_busy = await self._conversation_has_active_agent_run(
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
                has_busy = await self._conversation_has_active_agent_run(scoped, conversation_id)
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

    async def compare_and_set_memory_checkpoint(
        self,
        conversation_id: str,
        checkpoint: JsonObject,
        expected_updated_at: str | None,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Atomically compare-and-set the llm_memory_checkpoint inside conversation metadata."""
        checkpoint_json = json.dumps(checkpoint)
        try:
            async with write_scope(self, session) as scoped:
                from framework.services.response_write_fences import require_non_replay_writer

                require_non_replay_writer()
                await _fence_root_turn(scoped, conversation_id)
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
                result = await scoped.execute(
                    stmt,
                    {
                        "conversation_id": conversation_id,
                        "checkpoint_json": checkpoint_json,
                        "expected_updated_at": expected_updated_at,
                        "updated_at": utc_now_aware(),
                    },
                )
                row = result.first()
            if row is not None and session is None:
                await notify_conversation_stream_changed(conversation_id)
            return row is not None
        except SQLAlchemyError as e:
            e.add_note(f"Failed CAS update for memory checkpoint conversation_id={conversation_id}")
            raise

    async def compare_and_set_root_memory_checkpoint_source(
        self,
        *,
        conversation_id: str,
        checkpoint: JsonObject,
        expected_checkpoint: JsonObject | None,
        issuer: JsonObject,
        scope_partition_key: str | None,
        covered_prefix: list[JsonObject],
        summary_material: JsonObject,
        compacted_count: int,
        parent_call_id: str | None,
        root_call_id: str | None,
        trigger_reason: str | None,
    ) -> str:
        """Atomically commit a source-verified root checkpoint and its events.

        Optimistic: the source is verified (history rebuild, citation expansion, summary regrouping) without any row
        lock, against a snapshot of the conversation's ``structural_version`` and ``append_seq``. The write
        transaction then locks lease, run and conversation, and commits only when the stored checkpoint and both
        cursors still match that snapshot. A concurrent append re-runs the verification, at most
        ``CHECKPOINT_SOURCE_ATTEMPTS`` times.
        """
        from framework.agents.checkpoint_source import read_checkpoint_source_cursor, verify_root_checkpoint_source
        from framework.execution.root_turn_authority import RootTurnAuthorityLost
        from framework.services.conversation_service import ConversationService
        from framework.services.response_write_fences import guard_root_memory_checkpoint_source_in_session

        if checkpoint_source_inputs_unverifiable(
            checkpoint=checkpoint,
            summary_material=summary_material,
            compacted_count=compacted_count,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
        ):
            return "source_unverifiable"
        covered_until_seq = checkpoint.get("covered_until_seq")
        if type(covered_until_seq) is not int:
            return "source_unverifiable"

        try:
            for _attempt in range(CHECKPOINT_SOURCE_ATTEMPTS):
                async with session_scope(self, None) as session:
                    verified = await verify_root_checkpoint_source(
                        session,
                        source_json=self._checkpoint_source_json,
                        conversation_id=conversation_id,
                        checkpoint=checkpoint,
                        expected_checkpoint=expected_checkpoint,
                        covered_prefix=covered_prefix,
                        summary_material=summary_material,
                    )
                if isinstance(verified, str):
                    return verified

                async with session_scope(self, None) as session:
                    await session.begin()
                    parsed_issuer = await guard_root_memory_checkpoint_source_in_session(
                        session, issuer, scope_partition_key=scope_partition_key
                    )
                    if (
                        parsed_issuer.conversation_id != conversation_id
                        or parsed_issuer.response_root_call_id != root_call_id
                    ):
                        return "source_unverifiable"
                    locked = await read_checkpoint_source_cursor(session, conversation_id, lock=True)
                    if locked is None:
                        return "source_unverifiable"
                    if not json_values_equal(locked.stored_checkpoint, expected_checkpoint):
                        return "checkpoint_compare_lost"
                    if locked.versions != verified.versions or ConversationService.tool_result_eviction_watermark(
                        locked.metadata, None
                    ) != ConversationService.tool_result_eviction_watermark(verified.metadata, None):
                        # History moved after verification; release the locks and verify again.
                        await session.rollback()
                        continue

                    previous = verified.previous
                    events = compaction_events(
                        conversation_id=conversation_id,
                        checkpoint=checkpoint,
                        covered_until_seq=covered_until_seq,
                        prior_covered_seq=(previous.get("covered_until_seq", -1) if isinstance(previous, dict) else -1),
                        compacted_count=compacted_count,
                        parent_call_id=parent_call_id,
                        root_call_id=root_call_id,
                        trigger_reason=trigger_reason,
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
                            "updated_at": utc_now_aware(),
                        },
                    )
                    if result.first() is None:
                        return "checkpoint_compare_lost"

                    await write_compaction_events(
                        self,
                        session,
                        conversation_id=conversation_id,
                        events=events,
                        system_event_part_data=ConversationService._system_event_part_data,
                    )

                    await session.commit()
                await notify_conversation_stream_changed(conversation_id)
                return "checkpoint_written"
            return "checkpoint_compare_lost"
        except SQLAlchemyError as e:
            e.add_note(f"Failed source-bound memory checkpoint conversation_id={conversation_id}")
            raise
        except RootTurnAuthorityLost:
            return "source_unverifiable"

    @staticmethod
    def _checkpoint_source_json(messages: list[dict[str, Any]]) -> str:
        from framework.models.child_notice import CHILD_NOTICE_RESULT_KEY, ChildNoticeResult

        canonical = []
        for message in messages:
            result = message.get(CHILD_NOTICE_RESULT_KEY)
            if result is not None:
                if not isinstance(result, ChildNoticeResult):
                    raise ValueError("Invalid child-notice result in checkpoint source")
                # Its declared serialization excludes the per-model fitted preview, preserving original provenance.
                message = {**message, CHILD_NOTICE_RESULT_KEY: result.model_dump(mode="json")}
            canonical.append(message)
        return json.dumps(canonical, sort_keys=True, separators=(",", ":"), allow_nan=False)

    async def compare_and_set_scoped_memory_checkpoint(
        self,
        conversation_id: str,
        scope_key: str,
        checkpoint: JsonObject,
        expected_updated_at: str | None,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        """Atomically compare-and-set one scoped memory checkpoint inside conversation metadata."""
        checkpoint_json = json.dumps(checkpoint)
        try:
            async with write_scope(self, session) as scoped:
                from framework.services.response_write_fences import require_non_replay_writer

                require_non_replay_writer()
                await _fence_root_turn(scoped, conversation_id)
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
                result = await scoped.execute(
                    stmt,
                    {
                        "conversation_id": conversation_id,
                        "scope_key": scope_key,
                        "checkpoint_json": checkpoint_json,
                        "expected_updated_at": expected_updated_at,
                        "updated_at": utc_now_aware(),
                    },
                )
                row = result.first()
            if row is not None and session is None:
                await notify_conversation_stream_changed(conversation_id)
            return row is not None
        except SQLAlchemyError as e:
            e.add_note(f"Failed CAS update for scoped memory checkpoint conversation_id={conversation_id}")
            raise

    async def advance_tool_result_eviction_watermark(
        self, conversation_id: str, scope_key: str | None, through_seq: int, *, session: AsyncSession | None = None
    ) -> None:
        """Raise one history scope's tool-result eviction watermark to at least ``through_seq``.

        The root scope stores an integer under ``llm_tool_result_evicted_through_seq``; a
        delegated scope stores it under ``llm_scoped_tool_result_evicted_through_seq[scope_key]``.
        ``GREATEST`` keeps the watermark monotonic when two writers race.
        """
        if type(through_seq) is not int:
            raise TypeError("through_seq must be an int")
        if scope_key is None:
            stmt = text(
                """
                UPDATE conversations
                SET extra_metadata = COALESCE(extra_metadata::jsonb, '{}'::jsonb) || jsonb_build_object(
                    'llm_tool_result_evicted_through_seq',
                    GREATEST(
                        COALESCE(
                            (extra_metadata::jsonb ->> 'llm_tool_result_evicted_through_seq')::bigint,
                            CAST(:seq AS bigint)
                        ),
                        CAST(:seq AS bigint)
                    )
                )
                WHERE id = :conversation_id
                RETURNING id
                """
            )
        else:
            stmt = text(
                """
                UPDATE conversations
                SET extra_metadata = COALESCE(extra_metadata::jsonb, '{}'::jsonb) || jsonb_build_object(
                    'llm_scoped_tool_result_evicted_through_seq',
                    COALESCE(extra_metadata::jsonb -> 'llm_scoped_tool_result_evicted_through_seq', '{}'::jsonb)
                    || jsonb_build_object(
                        CAST(:scope_key AS text),
                        GREATEST(
                            COALESCE(
                                (
                                    extra_metadata::jsonb
                                        -> 'llm_scoped_tool_result_evicted_through_seq'
                                        ->> CAST(:scope_key AS text)
                                )::bigint,
                                CAST(:seq AS bigint)
                            ),
                            CAST(:seq AS bigint)
                        )
                    )
                )
                WHERE id = :conversation_id
                RETURNING id
                """
            )
        try:
            async with write_scope(self, session) as session:
                from framework.services.response_write_fences import require_non_replay_writer

                require_non_replay_writer()
                await _fence_root_turn(session, conversation_id)
                result = await session.execute(
                    stmt, {"conversation_id": conversation_id, "scope_key": scope_key, "seq": through_seq}
                )
                if result.first() is None:
                    raise LookupError(f"Conversation {conversation_id} does not exist")
        except SQLAlchemyError as e:
            e.add_note(f"Failed to advance tool-result eviction watermark conversation_id={conversation_id}")
            raise

    async def seconds_since_last_model_dispatch(
        self, conversation_id: str, model_name: str, *, session: AsyncSession | None = None
    ) -> float | None:
        """Seconds, on the database clock, since this conversation last dispatched a request to ``model_name``.

        Preparation is not dispatch permission. Retain admitted requests and
        uncertain/settled outcomes; a proven no-spend rejection cannot keep a
        provider cache warm, even if its HTTP request reached the provider.
        """
        async with session_scope(self, session) as scoped:
            return await scoped.scalar(
                text(
                    """
                    SELECT EXTRACT(EPOCH FROM now() - max(created_at))::float8
                    FROM provider_attempt_evidence
                    WHERE evidence #>> '{dispatch_evidence,conversation_id}' = :conversation_id
                      AND model_name = :model_name
                      AND phase IN ('dispatchable', 'unknown', 'settled')
                    """
                ),
                {"conversation_id": conversation_id, "model_name": model_name},
            )

    async def list_conversations(
        self,
        user_id: str | None = None,
        limit: int = 50,
        agent_id: str | None = None,
        origin_type: str | None = None,
        metadata_key: str | None = None,
        metadata_contains: JsonObject | None = None,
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

            stmt = stmt.order_by(desc(Conversation.updated_at), desc(Conversation.id)).limit(limit)
            result = await scoped_session.execute(stmt)
            conversations = result.scalars().all()

            return await self._list_conversation_data_with_run_flags(
                scoped_session,
                conversations,
                attention_user_id=attention_user_id,
            )

    async def count_conversations(
        self,
        user_id: str | None = None,
        agent_id: str | None = None,
        origin_type: str | None = None,
        metadata_key: str | None = None,
        metadata_contains: JsonObject | None = None,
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
            e.add_note(
                f"Failed to count conversations (user_id={user_id}, agent_id={agent_id}, origin_type={origin_type}, "
                f"context_ref_filter={context_ref_filter}, exclude_origin_type={exclude_origin_type}, "
                f"attention_status={attention_status}, attention_user_id={attention_user_id}, "
                f"access_level={access_level}, unread={unread}, viewer_user_id={viewer_user_id})"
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
                e.add_note(
                    f"Failed to count conversation inbox (user_id={user_id}, agent_id={agent_id}, "
                    f"origin_type={origin_type}, context_ref_filter={context_ref_filter}, "
                    f"exclude_origin_type={exclude_origin_type}, attention_user_id={attention_user_id}, "
                    f"access_level={access_level}, viewer_user_id={viewer_user_id})"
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
        session: AsyncSession | None = None,
    ) -> dict[str, str]:
        """Return priority active attention statuses for conversations."""
        if not conversation_ids:
            return {}
        async with session_scope(self, session) as scoped:
            return await self._conversation_attention_statuses(
                scoped,
                list(dict.fromkeys(conversation_ids)),
                user_id=user_id,
            )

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
            async with write_scope(self, None) as owned:
                await fence_run_admission_in_session(owned, run.conversation_id)
                db_run = self._conversation_run_row(run)
                owned.add(db_run)
            await notify_conversation_stream_changed(run.conversation_id)
            return self._conversation_run_to_data(db_run)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to create conversation run {run.id}")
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

    async def get_conversation_run(
        self, run_id: str, *, session: AsyncSession | None = None
    ) -> ConversationRunData | None:
        """Get a conversation run by ID."""
        try:
            async with session_scope(self, session) as scoped:
                db_run = await scoped.get(ConversationRun, run_id)
                return self._conversation_run_to_data(db_run) if db_run else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get conversation run {run_id}")
            raise

    async def has_active_foreground_conversation_run(
        self, conversation_id: str, *, session: AsyncSession | None = None
    ) -> bool:
        """Whether a human-requested root run is admitted for this conversation."""
        async with session_scope(self, session) as scoped:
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
        async with write_scope(self, session) as scoped:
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
        return self._conversation_run_to_data(db_run) if db_run else None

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
        async with write_scope(self, session) as scoped:
            await _fence_root_run(scoped, run_id)
            from framework.services.response_write_fences import seal_root_writer_in_session

            status, error_info = await seal_root_writer_in_session(
                scoped, run_id, outcome=status, error_info=error_info
            )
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
            finalized = self._conversation_run_to_data(db_run) if db_run else None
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
        async with write_scope(self, session) as scoped:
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
        return self._conversation_run_to_data(db_run) if db_run else None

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
        async with write_scope(self, session) as session:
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
            async with session_scope(self, session) as scoped_session:
                await _fence_root_run(scoped_session, run_id)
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
                updated = self._conversation_run_to_data(db_run)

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
            async with write_scope(self, session) as scoped:
                await _fence_root_run(scoped, run_id)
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

    @staticmethod
    def _conversation_runs_query(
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
            async with session_scope(self, session) as scoped:
                stmt = self._conversation_runs_query(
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
                return [self._conversation_run_to_data(run) for run in result.scalars().all()]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to list conversation runs for {conversation_id}")
            raise

    async def get_conversation_run_by_root_call_id(
        self, root_call_id: str, *, session: AsyncSession | None = None
    ) -> ConversationRunData | None:
        """Lookup a conversation run by its ``root_call_id``."""
        try:
            async with session_scope(self, session) as scoped:
                stmt = (
                    select(ConversationRun)
                    .where(ConversationRun.root_call_id == root_call_id)
                    .order_by(desc(ConversationRun.started_at))
                    .limit(1)
                )
                result = await scoped.execute(stmt)
                db_run = result.scalar_one_or_none()
                return self._conversation_run_to_data(db_run) if db_run else None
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
            async with session_scope(self, session) as scoped:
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
            async with session_scope(self, session) as scoped:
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

    def _agent_to_data(self, db_agent: Agent) -> AgentConfig:
        return agent_model_to_config(db_agent)
