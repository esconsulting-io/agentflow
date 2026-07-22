# pyright: reportCallIssue=false, reportArgumentType=false
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import and_, desc, exists, func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database._postgresql_helpers import _validate_optional_scope_filter
from framework.database.base import (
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
    visible_root_message_part_filter,
    visible_root_message_sql,
)
from framework.logging.enhanced_logger import get_logger
from framework.memory.recall import FTS_QUERY_TSQUERY_SQL

logger = get_logger()


class _ConversationSearchMixin:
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
        exclude_conversation_id: str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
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
                    exclude_conversation_id=exclude_conversation_id,
                    started_after=started_after,
                    started_before=started_before,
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
        exclude_conversation_id: str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return one (conversation_id, anchor_seq, score) row per conversation.

        Filters parts to the same visibility surface the legacy ILIKE search
        applied: active-view rows, root-level user/agent_text parts, with
        ``extra_metadata`` flags ``ui_hidden`` / ``hidden`` / ``injected`` not
        set to ``true``. Within each conversation, the highest-scoring part
        wins via ``DISTINCT ON``.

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
                          CAST(:exclude_conversation_id AS TEXT) IS NULL
                          OR c.id != :exclude_conversation_id
                      )
                      AND (CAST(:started_after AS TIMESTAMP) IS NULL OR cp.started_at >= :started_after)
                      AND (CAST(:started_before AS TIMESTAMP) IS NULL OR cp.started_at < :started_before)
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
                "exclude_conversation_id": exclude_conversation_id,
                "started_after": started_after,
                "started_before": started_before,
                "excluded_origin_types": excluded_origin_types or None,
                "limit": limit,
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
