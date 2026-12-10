"""Index-seeking pages and page-only status/feedback reads."""

from dataclasses import asdict
from typing import TYPE_CHECKING, cast

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database._mixin_contract import ConversationPagesHost
from framework.database.base import CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES
from framework.database.conversation_pages import ConversationPage, ConversationPageFilters, ConversationPagePosition
from framework.database.legacy_offset import with_legacy_offset
from framework.database.migration_models import (
    Conversation,
    ConversationPart,
    ConversationRun,
    visible_root_message_sql,
)
from framework.utils.db_session import session_scope

if TYPE_CHECKING:
    from framework.database.postgresql import PostgreSQLDatabase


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


class _ConversationPagesMixin(ConversationPagesHost):
    def _conversation_page_statement(
        self,
        *,
        filters: ConversationPageFilters,
        limit: int,
        after: ConversationPagePosition | None,
        partition_keys: tuple[str, ...] | None,
        legacy_offset: int = 0,
    ) -> sa.Select:
        database = cast("PostgreSQLDatabase", self)
        predicates = database._conversation_list_filters(**asdict(filters))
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
        database = cast("PostgreSQLDatabase", self)
        async with session_scope(database, session) as scoped_session:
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
            conversations = await database._list_conversation_data_with_run_flags(
                scoped_session, rows[:limit], attention_user_id=filters.attention_user_id, cursor_page=True
            )
            return ConversationPage(conversations, has_more=len(rows) > limit)

    async def _conversation_page_summaries(
        self, session: AsyncSession, conversation_ids: list[str]
    ) -> dict[str, tuple[str | None, bool, bool, bool]]:
        if not conversation_ids:
            return {}
        rows = await session.execute(
            sa.select(Conversation.id, *conversation_summary_columns()).where(Conversation.id.in_(conversation_ids))
        )
        return {id: (status, positive, negative, busy) for id, status, positive, negative, busy in rows}
