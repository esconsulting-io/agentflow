# pyright: reportCallIssue=false, reportArgumentType=false
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import and_, desc, exists, func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database._mixin_contract import ConversationSearchHost
from framework.database._postgresql_helpers import FTS_QUERY_TSQUERY_SQL, _validate_optional_scope_filter
from framework.database.base import (
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_ATTENTION_PRIORITIES,
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    ConversationData,
    ConversationRecallMatch,
)
from framework.database.migration_models import (
    Conversation,
    ConversationMarker,
    ConversationPart,
    ConversationRun,
    ConversationUserState,
    visible_message_flag_sql,
    visible_root_message_part_filter,
    visible_root_message_sql,
)
from framework.logging.enhanced_logger import get_logger
from framework.services.execution_contract import EXECUTION_REQUEST_PART_TYPES, EXECUTION_RESPONSE_PART_TYPES
from framework.utils.db_session import session_scope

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


class _ConversationSearchMixin(ConversationSearchHost):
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
        async with session_scope(self, session) as scoped:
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
            async with session_scope(self, session) as scoped:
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
                            conversation=self._conversation_to_data(conv),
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

    async def _list_conversation_data_with_run_flags(
        self,
        session: AsyncSession,
        conversations: list[Conversation],
        *,
        include_message_counts: bool = True,
        attention_user_id: str | None = None,
        cursor_page: bool = False,
    ) -> list[ConversationData]:
        conv_ids = [c.id for c in conversations]
        page_summaries = {}
        if cursor_page:
            page_summaries = await self._conversation_page_summaries(session, conv_ids)
            busy_ids = {id for id, (_, _, _, busy) in page_summaries.items() if busy}
            message_counts = {}
            feedback_summary = {id: (positive, negative) for id, (_, positive, negative, _) in page_summaries.items()}
            include_message_counts = False
        else:
            busy_ids = await self._conversation_ids_with_active_agent_run(session, conv_ids)
            message_counts, feedback_summary = await self._conversation_message_stats(
                session, conv_ids, include_message_counts=include_message_counts
            )
        read_states = await self._conversation_read_states(session, conv_ids, user_id=attention_user_id)
        access_levels = await self._conversation_access_levels(session, conv_ids, user_id=attention_user_id)
        attention_statuses, goal_attention_since = await self._conversation_attention_projection(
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
                active_goal_attention_since=goal_attention_since.get(conv.id),
                last_read_at=read_states.get(conv.id),
                access_level=access_levels.get(conv.id),
                has_positive_feedback=feedback_summary.get(conv.id, (False, False))[0],
                has_negative_feedback=feedback_summary.get(conv.id, (False, False))[1],
                latest_run_status=page_summaries.get(conv.id, (None, False, False, False))[0],
            )
            for conv in conversations
        ]
