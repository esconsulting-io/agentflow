"""Conversation listing, search, cursor pages and their shared predicates."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy import (
    and_,
    case,
    desc,
    exists,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import InvalidRequestError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database import row_mapping
from agentflow_core.database._conversation_list_predicates import (
    context_ref_filter_clause,
    feedback_filter,
    origin_type_filters,
)
from agentflow_core.database._postgresql_helpers import (
    FTS_QUERY_TSQUERY_SQL,
    _validate_optional_scope_filter,
)
from agentflow_core.database.base import (
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_ATTENTION_PRIORITIES,
    CONVERSATION_ATTENTION_STATUSES,
    CONVERSATION_GRANT_ACCESS_LEVELS,
    CONVERSATION_GRANT_ACCESS_ORDER,
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    CONVERSATION_TENANT_GRANTEE_ID,
    ConversationData,
    ConversationHistoryCursor,
    ConversationInboxCountsData,
    ConversationRecallMatch,
    validate_conversation_origin_type_filter,
)
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.conversation_pages import (
    ConversationPage,
    ConversationPageFilters,
    ConversationPagePosition,
)
from agentflow_core.database.legacy_offset import with_legacy_offset
from agentflow_core.database.migration_models import (
    Conversation,
    ConversationGrant,
    ConversationMarker,
    ConversationPart,
    ConversationRun,
    ConversationTopicAssignment,
    ConversationUserState,
    foreground_run_filter,
    visible_message_flag_sql,
    visible_root_message_part_filter,
    visible_root_message_sql,
)
from agentflow_core.execution_contract import (
    EXECUTION_REQUEST_PART_TYPES,
    EXECUTION_RESPONSE_PART_TYPES,
)
from agentflow_core.identity.principal import EVALUATION_SERVICE_IDENTITY
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool

logger = get_logger()

# ``ts_headline`` options for the match-centred excerpt shown on a recall
# anchor: up to two fragments of 20-60 words around the hit, matched words
# wrapped in « ».
_SNIPPET_HEADLINE_OPTIONS = 'MaxFragments=2, MaxWords=60, MinWords=20, FragmentDelimiter=" … ", StartSel=«, StopSel=»'


# Part types an exact current-conversation search may anchor on.
_CURRENT_SEARCH_PART_TYPES = sorted(
    {
        "user",
        AGENT_TEXT_PART_TYPE,
        *EXECUTION_REQUEST_PART_TYPES,
        *EXECUTION_RESPONSE_PART_TYPES,
    }
)


def _fts_scope_sql(conversation_id: str | None) -> tuple[str, str, str, str, str]:
    """Literal SQL fragments for past search (best part per conversation) or exact current-conversation search.

    Returns ``(part_scope, search_vector, document_join, distinct, inner_order)``.
    """
    if conversation_id is None:
        return (
            visible_root_message_sql("cp"),
            "cp.content_tsvector",
            "",
            "DISTINCT ON (cp.conversation_id)",
            "cp.conversation_id, all_terms DESC, score DESC, cp.seq ASC",
        )
    part_scope_sql = (
        "cp.replaced_at IS NULL\n"
        "AND cp.part_type = ANY(CAST(:current_part_types AS TEXT[]))\n"
        f"{visible_message_flag_sql('cp')}\n"
        "AND (CAST(:parent_call_id AS TEXT) IS NULL OR cp.parent_call_id = :parent_call_id)"
    )
    # Tool args/results have no stored vector; compute it once per row.
    document_join_sql = (
        "CROSS JOIN LATERAL (SELECT to_tsvector('english', "
        "concat_ws(' ', cp.content, cp.input_data::text, cp.output_data::text)) AS vector) doc"
    )
    return part_scope_sql, "doc.vector", document_join_sql, "", "all_terms DESC, score DESC, cp.seq ASC"


def conversation_summary_columns() -> tuple[sa.ColumnElement, sa.ColumnElement, sa.ColumnElement, sa.ColumnElement]:
    """Latest status, independent feedback, and active flag, correlated to Conversation.

    List, metadata and timeline reads share these indexed probes so a transcript
    and its list row cannot disagree about the saved latest-run outcome.
    """
    latest_run = (
        sa.select(ConversationRun.status)
        .where(ConversationRun.conversation_id == Conversation.id)
        .order_by(ConversationRun.started_at.desc(), ConversationRun.id.desc())
        .limit(1)
        .correlate(Conversation)
        .scalar_subquery()
    )

    def feedback_exists(rating: str):
        # A scalar LIMIT prevents PostgreSQL turning correlated EXISTS into
        # a hashed subplan that reads feedback across the entire tenant.
        return sa.func.coalesce(
            sa.select(sa.literal(True))
            .where(
                ConversationPart.conversation_id == Conversation.id,
                # These fixed predicate values must stay literals so a
                # prepared generic plan can use the matching partial index.
                ConversationPart.part_type == sa.literal_column("'agent_text'"),
                ConversationPart.feedback == rating,
                sa.text(visible_root_message_sql("conversation_parts")),
                sa.or_(
                    ConversationPart.status.is_(None),
                    ConversationPart.status != sa.literal_column("'pending_reflection'"),
                ),
            )
            .limit(1)
            .correlate(Conversation)
            .scalar_subquery(),
            False,
        )

    active_run = sa.func.coalesce(
        sa.select(sa.literal(True))
        .where(
            ConversationRun.conversation_id == Conversation.id,
            ConversationRun.status.in_(
                tuple(sa.literal_column(f"'{status}'") for status in sorted(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES))
            ),
        )
        .limit(1)
        .correlate(Conversation)
        .scalar_subquery(),
        False,
    )

    return (
        latest_run.label("latest_run_status"),
        feedback_exists("thumbs_up").label("has_positive_feedback"),
        feedback_exists("thumbs_down").label("has_negative_feedback"),
        active_run.label("has_active_generation"),
    )


@dataclass
class ConversationReadStore:
    db: PostgreSQLSessionPool

    async def has_active_foreground_conversation_run(
        self, conversation_id: str, *, session: AsyncSession | None = None
    ) -> bool:
        """Whether a human-requested root run is admitted for this conversation."""
        async with session_scope(self.db, session) as scoped:
            return bool(
                await scoped.scalar(
                    select(exists().where(ConversationRun.conversation_id == conversation_id, foreground_run_filter()))
                )
            )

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
        async with session_scope(self.db, session) as scoped:
            row = (await scoped.execute(statement)).one_or_none()
            return ConversationHistoryCursor(row.structural_version, row.append_seq) if row is not None else None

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
        title_query: str | None = None,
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
        if title_query is not None:
            title = func.coalesce(func.nullif(Conversation.title, ""), "New Conversation")
            filters.append(title.icontains(title_query, autoescape=True))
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
            filters.append(
                ConversationGrantStore.conversation_grant_exists(user_id=user_id, required_access_level="viewer")
            )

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
        async with session_scope(self.db, session) as scoped_session:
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
            async with session_scope(self.db, session) as scoped_session:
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
        scope_partition_keys: tuple[str, ...] | None = None,
        session: AsyncSession | None = None,
    ) -> ConversationInboxCountsData:
        """Count every inbox badge bucket for a user-scoped or explicit tenant-scoped snapshot."""
        if user_id is None and not allow_tenant_scope:
            raise ValueError("count_conversation_inbox requires user_id unless tenant scope is explicit")
        if viewer_user_id is None:
            raise ValueError("conversation inbox counts require a viewer user id")
        if attention_user_id is not None and attention_user_id != viewer_user_id:
            raise ValueError("conversation inbox counts require attention_user_id and viewer_user_id to match")
        async with session_scope(self.db, session) as scoped_session:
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
                scope_partition_keys=scope_partition_keys,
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
        async with session_scope(self.db, session) as scoped:
            return await self._conversation_attention_statuses(
                scoped,
                list(dict.fromkeys(conversation_ids)),
                user_id=user_id,
            )

    def _conversation_page_statement(
        self,
        *,
        filters: ConversationPageFilters,
        limit: int,
        after: ConversationPagePosition | None,
        partition_keys: tuple[str, ...] | None,
        legacy_offset: int = 0,
    ) -> sa.Select:
        predicates = self._conversation_list_filters(**asdict(filters))
        if after is not None:
            predicates.append(sa.tuple_(Conversation.updated_at, Conversation.id) < (after.updated_at, after.id))
        order = (Conversation.updated_at.desc(), Conversation.id.desc())
        if partition_keys is None:
            return with_legacy_offset(
                sa.select(Conversation).where(*predicates).order_by(*order).limit(limit + 1), legacy_offset
            )
        if len(partition_keys) <= 1:
            return with_legacy_offset(
                sa.select(Conversation)
                .where(*predicates, Conversation.scope_partition_key.in_(partition_keys))
                .order_by(*order)
                .limit(limit + 1),
                legacy_offset,
            )
        # A global IN predicate can walk the tenant index or sort the entire HQ.
        # Each child instead contributes at most limit+1 indexed candidates;
        # only that bounded set is sorted, then full rows are loaded for winners.
        partitions = sa.select(sa.func.unnest(sa.cast(list(partition_keys), ARRAY(sa.String))).label("key")).subquery()
        candidates = (
            sa.select(Conversation.id, Conversation.updated_at)
            .where(*predicates, Conversation.scope_partition_key == partitions.c.key)
            .order_by(*order)
            .limit(limit + 1 + max(legacy_offset, 0))
            .correlate(partitions)
            .lateral()
        )
        winners = with_legacy_offset(
            sa.select(candidates.c.id, candidates.c.updated_at)
            .select_from(partitions.join(candidates, sa.true()))
            .order_by(candidates.c.updated_at.desc(), candidates.c.id.desc())
            .limit(limit + 1),
            legacy_offset,
        ).subquery()
        return sa.select(Conversation).join(winners, Conversation.id == winners.c.id).order_by(*order)

    async def list_conversation_page(
        self,
        *,
        filters: ConversationPageFilters,
        limit: int,
        after: ConversationPagePosition | None = None,
        partition_keys: tuple[str, ...] | None = None,
        legacy_offset: int = 0,
        session: AsyncSession | None = None,
    ) -> ConversationPage:
        if not 1 <= limit <= 100:
            raise ValueError("Conversation page limit must be between 1 and 100")
        async with session_scope(self.db, session) as scoped_session:
            result = await scoped_session.execute(
                self._conversation_page_statement(
                    filters=filters,
                    limit=limit,
                    after=after,
                    partition_keys=partition_keys,
                    legacy_offset=legacy_offset,
                )
            )
            rows = list(result.scalars().all())
            # Never hydrate the lookahead row, including status/feedback.
            conversations = await self._list_conversation_data_with_run_flags(
                scoped_session, rows[:limit], attention_user_id=filters.attention_user_id, cursor_page=True
            )
            return ConversationPage(conversations, has_more=len(rows) > limit)

    async def conversation_page_summaries(
        self, session: AsyncSession, conversation_ids: list[str]
    ) -> dict[str, tuple[str | None, bool, bool, bool]]:
        if not conversation_ids:
            return {}
        rows = await session.execute(
            sa.select(Conversation.id, *conversation_summary_columns()).where(Conversation.id.in_(conversation_ids))
        )
        return {id: (status, positive, negative, busy) for id, status, positive, negative, busy in rows}

    async def search_conversations(
        self,
        query: str,
        limit: int = 20,
        user_id: str | None = None,
        agent_id: str | None = None,
        attention_user_id: str | None = None,
        exclude_origin_type: str | None = None,
        min_score: float = 0.0,
        scope_partition_key: str | None = None,
        *,
        session: AsyncSession | None = None,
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
        async with session_scope(self.db, session) as scoped:
            scoped_user_id = _validate_optional_scope_filter(user_id, "user_id")
            scoped_agent_id = _validate_optional_scope_filter(agent_id, "agent_id")
            search_text = query.strip()
            if not search_text:
                return []

            ranked = await self._fts_rank_conversation_parts(
                scoped,
                search_text,
                limit=limit * 2,
                user_id=scoped_user_id,
                agent_id=scoped_agent_id,
                min_score=min_score,
                exclude_origin_type=exclude_origin_type,
                scope_partition_key=scope_partition_key,
            )
            ranked_ids = [row["conversation_id"] for row in ranked]

            scope_filters = self._conversation_list_filters(
                user_id=scoped_user_id,
                agent_id=scoped_agent_id,
                exclude_origin_type=exclude_origin_type,
                scope_partition_key=scope_partition_key,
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
                ranked_result = await scoped.execute(ranked_stmt)
                ranked_by_id = {str(row.id): row for row in ranked_result.scalars().all()}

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
                title_result = await scoped.execute(title_stmt)
                ordered.extend(title_result.scalars().all())

            return await self._list_conversation_data_with_run_flags(
                scoped,
                ordered,
                include_message_counts=False,
                attention_user_id=attention_user_id,
            )

    async def search_conversations_for_recall(
        self,
        query: str,
        *,
        user_id: str,
        agent_id: str | None,
        limit: int = 5,
        min_score: float = 0.0,
        exclude_origin_type: str | None = None,
        exclude_conversation_id: str | None = None,
        conversation_id: str | None = None,
        parent_call_id: str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        scope_partition_key: str | None = None,
        session: AsyncSession | None = None,
    ) -> list[ConversationRecallMatch]:
        """FTS-rank persisted parts into recall anchors.

        Past search returns one best anchor per conversation. Exact
        current-conversation search may return multiple anchors for separated
        matching turns. The tsquery ORs the query terms, so any term can match;
        anchors containing every term rank first, then by part-level ``ts_rank``.

        Past-conversation callers enforce per-agent scope with ``agent_id``.
        Current-conversation callers instead pass the exact ``conversation_id``;
        one of those two scopes is required.
        """
        search_text = query.strip()
        if not search_text:
            return []
        scoped_user_id = _validate_optional_scope_filter(user_id, "user_id")
        if scoped_user_id is None:
            raise ValueError("search_conversations_for_recall requires user_id")
        scoped_agent_id = _validate_optional_scope_filter(agent_id, "agent_id")
        scoped_conversation_id = _validate_optional_scope_filter(conversation_id, "conversation_id")
        if (scoped_agent_id is None) == (scoped_conversation_id is None):
            raise ValueError("search_conversations_for_recall requires exactly one of agent_id or conversation_id")
        if scoped_conversation_id is not None and exclude_conversation_id is not None:
            raise ValueError("exclude_conversation_id cannot be combined with exact conversation_id scope")
        scoped_parent_call_id = _validate_optional_scope_filter(parent_call_id, "parent_call_id")
        if scoped_parent_call_id is not None and scoped_conversation_id is None:
            raise ValueError("parent_call_id requires exact conversation_id scope")
        try:
            async with session_scope(self.db, session) as scoped:
                ranked = await self._fts_rank_conversation_parts(
                    scoped,
                    search_text,
                    limit=limit,
                    user_id=scoped_user_id,
                    agent_id=scoped_agent_id,
                    min_score=min_score,
                    exclude_origin_type=exclude_origin_type,
                    exclude_conversation_id=exclude_conversation_id,
                    conversation_id=scoped_conversation_id,
                    parent_call_id=scoped_parent_call_id,
                    started_after=started_after,
                    started_before=started_before,
                    scope_partition_key=scope_partition_key,
                )
                if not ranked:
                    return []
                ranked_ids = [row["conversation_id"] for row in ranked]

                conditions = [
                    *self._conversation_list_filters(
                        user_id=scoped_user_id,
                        agent_id=scoped_agent_id,
                        exclude_origin_type=exclude_origin_type,
                        scope_partition_key=scope_partition_key,
                        conversation_id=scoped_conversation_id,
                    ),
                    Conversation.id.in_(ranked_ids),
                ]
                conv_rows = (await scoped.execute(select(Conversation).where(and_(*conditions)))).scalars().all()
                conv_by_id = {row.id: row for row in conv_rows}

                matches: list[ConversationRecallMatch] = []
                for row in ranked:
                    conv = conv_by_id.get(row["conversation_id"])
                    if conv is None:
                        # Filtered out by user/agent/origin scope — skip.
                        continue
                    matches.append(
                        ConversationRecallMatch(
                            conversation=row_mapping.conversation_to_data(conv),
                            anchor_seq=int(row["anchor_seq"]),
                            score=float(row["score"]),
                            snippet=str(row["snippet"]),
                        )
                    )
                    if len(matches) >= limit:
                        break
                return matches

        except SQLAlchemyError as e:
            e.add_note(f"Failed to recall conversations for {user_id}/{agent_id}")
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
        exclude_conversation_id: str | None = None,
        conversation_id: str | None = None,
        parent_call_id: str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        scope_partition_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return ranked (conversation_id, anchor_seq, score, snippet) rows.

        ``snippet`` is a ``ts_headline`` excerpt around the hit, computed only
        for the at most ``limit`` returned rows.

        Past-conversation search returns the best part per conversation.
        Exact current-conversation search returns several part-level anchors
        so separated matching turns can each be reconstructed.

        Conversation-level filters (``c.archived_at IS NULL``, grant scope,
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

        For past search, ``DISTINCT ON`` requires the leading ORDER BY column
        to match the distinct key, so the rank-ordered LIMIT (all-terms matches
        first, then ``ts_rank``) is applied via a wrapping SELECT.

        Retired unpublished drafts stored as ``pending_reflection`` never anchor
        a match: every reader filters them out, so an anchor on one could not
        be rendered.
        """
        excluded_origin_types = [part.strip() for part in (exclude_origin_type or "").split(",") if part.strip()]
        current_part_types = _CURRENT_SEARCH_PART_TYPES
        part_scope_sql, search_vector_sql, document_join_sql, distinct_sql, inner_order_sql = _fts_scope_sql(
            conversation_id
        )
        result = await session.execute(
            text(
                f"""
                SELECT
                    top.conversation_id,
                    top.anchor_seq,
                    top.score,
                    ts_headline(
                        'english',
                        concat_ws(' ', p.content, p.input_data::text, p.output_data::text),
                        {FTS_QUERY_TSQUERY_SQL},
                        :headline_options
                    ) AS snippet
                FROM (
                SELECT conversation_id, part_id, anchor_seq, score, all_terms
                FROM (
                    SELECT {distinct_sql}
                        cp.conversation_id,
                        cp.id AS part_id,
                        cp.seq AS anchor_seq,
                        ts_rank({search_vector_sql}, {FTS_QUERY_TSQUERY_SQL}) AS score,
                        ({search_vector_sql} @@ plainto_tsquery('english', :query)) AS all_terms
                    FROM conversation_parts cp
                    JOIN conversations c ON c.id = cp.conversation_id
                    {document_join_sql}
                    WHERE {part_scope_sql}
                      AND (cp.status IS NULL OR cp.status != 'pending_reflection')
                      AND {search_vector_sql} @@ {FTS_QUERY_TSQUERY_SQL}
                      AND ts_rank({search_vector_sql}, {FTS_QUERY_TSQUERY_SQL}) >= CAST(:min_score AS double precision)
                      AND c.archived_at IS NULL
                      AND (
                          CAST(:scope_partition_key AS TEXT) IS NULL
                          OR c.scope_partition_key = :scope_partition_key
                      )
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
                          CAST(:exclude_conversation_id AS TEXT) IS NULL
                          OR c.id != :exclude_conversation_id
                      )
                      AND (
                          CAST(:conversation_id AS TEXT) IS NULL
                          OR c.id = :conversation_id
                      )
                      AND (CAST(:started_after AS timestamptz) IS NULL OR cp.started_at >= :started_after)
                      AND (CAST(:started_before AS timestamptz) IS NULL OR cp.started_at < :started_before)
                      AND (
                          CAST(:excluded_origin_types AS TEXT[]) IS NULL
                          OR NOT (c.origin_type = ANY(CAST(:excluded_origin_types AS TEXT[])))
                      )
                    ORDER BY {inner_order_sql}
                ) ranked
                ORDER BY all_terms DESC, score DESC, anchor_seq ASC
                LIMIT :limit
                ) top
                JOIN conversation_parts p ON p.id = top.part_id
                ORDER BY top.all_terms DESC, top.score DESC, top.anchor_seq ASC
                """  # noqa: S608  # QRY-5[sql-builder]: literal fragments chosen by conversation scope; values are bind params
            ),
            {
                "query": query,
                "min_score": min_score,
                "user_id": user_id,
                "agent_id": agent_id,
                "exclude_conversation_id": exclude_conversation_id,
                "conversation_id": conversation_id,
                "parent_call_id": parent_call_id,
                "current_part_types": current_part_types,
                "started_after": started_after,
                "started_before": started_before,
                "excluded_origin_types": excluded_origin_types or None,
                "limit": limit,
                "scope_partition_key": scope_partition_key,
                "headline_options": _SNIPPET_HEADLINE_OPTIONS,
            },
        )
        return [dict(r) for r in result.mappings().all()]

    async def conversation_has_active_agent_run(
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

    async def _conversation_message_stats(
        self,
        session: AsyncSession,
        conversation_ids: list[str],
        *,
        include_message_counts: bool,
    ) -> tuple[dict[str, int], dict[str, tuple[bool, bool]]]:
        """Aggregate visible message counts and feedback once per conversation."""
        if not conversation_ids:
            return {}, {}
        columns = [
            ConversationPart.conversation_id,
            func.bool_or(
                and_(ConversationPart.part_type == AGENT_TEXT_PART_TYPE, ConversationPart.feedback == "thumbs_up")
            ),
            func.bool_or(
                and_(ConversationPart.part_type == AGENT_TEXT_PART_TYPE, ConversationPart.feedback == "thumbs_down")
            ),
        ]
        filters = [ConversationPart.conversation_id.in_(conversation_ids), *visible_root_message_part_filter()]
        if include_message_counts:
            columns.append(func.count())
        else:
            # Search needs feedback badges, not history counts. Keep this path
            # eligible for the sparse feedback index as unreviewed history grows.
            filters.extend(
                (
                    ConversationPart.part_type == AGENT_TEXT_PART_TYPE,
                    ConversationPart.feedback.in_(("thumbs_up", "thumbs_down")),
                )
            )
        result = await session.execute(select(*columns).where(*filters).group_by(ConversationPart.conversation_id))
        counts: dict[str, int] = {}
        feedback: dict[str, tuple[bool, bool]] = {}
        for row in result.all():
            key = str(row[0])
            feedback[key] = (bool(row[1]), bool(row[2]))
            if include_message_counts:
                counts[key] = int(row[3])
        return counts, feedback

    async def _conversation_attention_projection(
        self,
        session: AsyncSession,
        conversation_ids: list[str],
        *,
        user_id: str | None = None,
    ) -> tuple[dict[str, str], dict[str, datetime]]:
        """Priority attention status and matching goal episode start per conversation."""
        if not conversation_ids:
            return {}, {}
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
            select(
                ConversationMarker.conversation_id,
                ConversationMarker.kind,
                ConversationMarker.source_type,
                ConversationMarker.created_at,
            ).where(and_(*clauses))
        )
        priority = {kind: index for index, kind in enumerate(CONVERSATION_ATTENTION_PRIORITIES)}
        statuses: dict[str, str] = {}
        goal_attention_since: dict[str, datetime] = {}
        for conversation_id, kind, source_type, created_at in result.all():
            conversation_key = str(conversation_id)
            existing = statuses.get(conversation_key)
            if existing is not None and priority[kind] > priority[existing]:
                continue
            if existing is None or priority[kind] < priority[existing]:
                statuses[conversation_key] = str(kind)
                goal_attention_since.pop(conversation_key, None)
            if source_type == "goal":
                goal_attention_since[conversation_key] = created_at
        return statuses, goal_attention_since

    async def _conversation_attention_statuses(
        self,
        session: AsyncSession,
        conversation_ids: list[str],
        *,
        user_id: str | None = None,
    ) -> dict[str, str]:
        statuses, _goal_attention_since = await self._conversation_attention_projection(
            session,
            conversation_ids,
            user_id=user_id,
        )
        return statuses

    async def conversation_read_states(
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

    async def _list_conversation_data_with_run_flags(
        self,
        session: AsyncSession,
        conversations: Sequence[Conversation],
        *,
        include_message_counts: bool = True,
        attention_user_id: str | None = None,
        cursor_page: bool = False,
    ) -> list[ConversationData]:
        conv_ids = [c.id for c in conversations]
        page_summaries = {}
        if cursor_page:
            page_summaries = await self.conversation_page_summaries(session, conv_ids)
            busy_ids = {id for id, (_, _, _, busy) in page_summaries.items() if busy}
            message_counts = {}
            feedback_summary = {id: (positive, negative) for id, (_, positive, negative, _) in page_summaries.items()}
            include_message_counts = False
        else:
            busy_ids = await self._conversation_ids_with_active_agent_run(session, conv_ids)
            message_counts, feedback_summary = await self._conversation_message_stats(
                session, conv_ids, include_message_counts=include_message_counts
            )
        read_states = await self.conversation_read_states(session, conv_ids, user_id=attention_user_id)
        access_levels = await ConversationGrantStore(self.db).conversation_access_levels(
            session, conv_ids, user_id=attention_user_id
        )
        attention_statuses, goal_attention_since = await self._conversation_attention_projection(
            session,
            conv_ids,
            user_id=attention_user_id,
        )
        return [
            row_mapping.conversation_to_data(
                conv,
                has_active_generation=(conv.id in busy_ids),
                message_count=message_counts.get(conv.id, 0) if include_message_counts else None,
                attention_status=attention_statuses.get(conv.id),
                active_goal_attention_since=goal_attention_since.get(conv.id),
                last_read_at=read_states.get(conv.id),
                access_level=access_levels.get(conv.id),
                has_positive_feedback=feedback_summary.get(conv.id, (False, False))[0],
                has_negative_feedback=feedback_summary.get(conv.id, (False, False))[1],
                latest_run_status=page_summaries.get(conv.id, (None, False, False, False))[0],
            )
            for conv in conversations
        ]
