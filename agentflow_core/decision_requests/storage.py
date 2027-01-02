"""Tenant-local inbox projection. Chat questions remain owned by the chat runtime."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.migration_models import (
    Agent,
    Conversation,
    ConversationPart,
    DecisionRequest,
    NonblockingQuestion,
)
from agentflow_core.decision_requests.errors import DecisionInvalid, DecisionNotFound
from agentflow_core.decision_requests.models import Decision, DecisionFilter, DecisionPage, InboxContext
from agentflow_core.listing_cursor import decode_keyset_cursor, encode_keyset_cursor, listing_context
from agentflow_core.models.question_models import agent_question_item

# The static predicate must match both partial indexes even on generic prepared plans.
PENDING = sa.literal_column("'pending'")


def _requests(user_id: str) -> sa.Select:
    r = DecisionRequest
    return sa.select(
        r.id,
        sa.literal("request").label("kind"),
        r.status,
        r.title,
        r.context,
        r.questions,
        r.recommended_option_id,
        r.source,
        r.link,
        r.due_at,
        sa.null().label("conversation_id"),
        sa.null().label("conversation_title"),
        r.answers,
        r.created_at,
        r.closed_at,
    ).where(r.user_id == user_id)


def _questions(user_id: str) -> sa.Select:
    q = NonblockingQuestion
    return (
        sa.select(
            q.id,
            sa.literal("agent_question").label("kind"),
            q.status,
            sa.null().label("title"),
            sa.null().label("context"),
            q.questions,
            sa.null().label("recommended_option_id"),
            Agent.name.label("source"),
            sa.null().label("link"),
            sa.null().label("due_at"),
            q.conversation_id,
            Conversation.title.label("conversation_title"),
            q.answers,
            q.created_at,
            q.answered_at.label("closed_at"),
        )
        .join(Conversation, q.conversation_id == Conversation.id)
        .join(Agent, Conversation.agent_id == Agent.id)
        .where(
            q.user_id == user_id,
            Conversation.live(),
            # A question can arrive ahead of the tool part. Only a known superseded turn retires it.
            ~sa.exists().where(
                ConversationPart.call_id == q.call_id,
                ConversationPart.conversation_id == q.conversation_id,
                ConversationPart.replaced_at.is_not(None),
            ),
            Conversation.scope_partition_key.is_(None),
            ConversationGrantStore.conversation_grant_exists(user_id=user_id, required_access_level="editor"),
        )
    )


def _decision(row: sa.RowMapping) -> Decision:
    values = dict(row)
    if values["kind"] == "agent_question":
        questions = [agent_question_item(item) for item in values["questions"]]
        values["questions"] = questions
        values["title"] = (
            questions[0].prompt if len(questions) == 1 else f"{len(questions)} questions from {values['source']}"
        )
        if values["status"] == "answered" and values["answers"] == {}:
            values["status"] = "skipped"
    return Decision.model_validate(values)


def external_decision(row: DecisionRequest) -> Decision:
    """Project a just-written row with the same public fields as a listing."""
    return Decision.model_validate(
        {
            "kind": "request",
            "conversation_id": None,
            "conversation_title": None,
            "id": row.id,
            "title": row.title,
            "status": row.status,
            "context": row.context,
            "questions": row.questions,
            "recommended_option_id": row.recommended_option_id,
            "source": row.source,
            "link": row.link,
            "due_at": row.due_at,
            "answers": row.answers,
            "created_at": row.created_at,
            "closed_at": row.closed_at,
        }
    )


async def read_question(session: AsyncSession, user_id: str, decision_id: str, *, lock: bool = False) -> Decision:
    stmt = _questions(user_id).where(NonblockingQuestion.id == decision_id)
    if lock:
        # Serialize against deletion and regeneration before locking the child. KEY SHARE
        # stays compatible with chat's counter and activity writes. Recheck in a fresh
        # statement after any wait so we see a concurrent revoke or replaced part.
        parent = stmt.with_only_columns(Conversation.id, maintain_column_froms=True).with_for_update(
            read=True, key_share=True, of=Conversation
        )
        if await session.scalar(parent) is None:
            raise DecisionNotFound
        stmt = stmt.with_for_update(of=NonblockingQuestion)
    row = (await session.execute(stmt)).mappings().one_or_none()
    if row is None:
        raise DecisionNotFound
    return _decision(row)


async def read_decision(session: AsyncSession, user_id: str, decision_id: str) -> Decision:
    query = (
        _requests(user_id)
        .where(DecisionRequest.id == decision_id)
        .union_all(_questions(user_id).where(NonblockingQuestion.id == decision_id))
    )
    row = (await session.execute(query)).mappings().one_or_none()
    if row is None:
        raise DecisionNotFound
    return _decision(row)


def _position(cursor: str, context: str, order: str) -> tuple[datetime, str, str]:
    try:
        position = decode_keyset_cursor(cursor, context=context, order=order, fields=("created_at", "id", "kind"))
        instant = datetime.fromisoformat(position["created_at"])
        if (
            instant.tzinfo is None
            or instant.isoformat() != position["created_at"]
            or position["kind"] not in ("agent_question", "request")
        ):
            raise DecisionInvalid
        return instant, position["id"], position["kind"]
    except ValueError:
        raise DecisionInvalid from None


async def page(
    session: AsyncSession, ctx: InboxContext, status: DecisionFilter, limit: int, cursor: str | None
) -> DecisionPage:
    user_id = ctx.principal.user_id
    oldest = status == "pending"
    context = listing_context(resource="decision_requests", tenant=ctx.tenant, user=user_id, status=status)
    order = "created_at,id,kind:" + ("asc" if oldest else "desc")
    position = _position(cursor, context, order) if cursor is not None and cursor != "" else None
    direction = sa.asc if oldest else sa.desc

    def branch(stmt: sa.Select) -> sa.Select:
        columns = stmt.selected_columns
        if oldest:
            stmt = stmt.where(columns.status == PENDING)
        elif status == "closed":
            stmt = stmt.where(columns.status != PENDING)
        if position is not None:
            key = sa.tuple_(columns.created_at, columns.id, columns.kind)
            stmt = stmt.where(key > position if oldest else key < position)
        return stmt.order_by(direction(columns.created_at), direction(columns.id)).limit(limit + 1)

    merged = sa.union_all(branch(_requests(user_id)), branch(_questions(user_id))).subquery()
    stmt = (
        sa.select(merged)
        .order_by(direction(merged.c.created_at), direction(merged.c.id), direction(merged.c.kind))
        .limit(limit + 1)
    )
    rows = (await session.execute(stmt)).mappings().all()
    decisions = [_decision(row) for row in rows[:limit]]
    next_cursor = None
    if len(rows) > limit:
        last = decisions[-1]
        next_cursor = encode_keyset_cursor(
            {"created_at": last.created_at.isoformat(), "id": last.id, "kind": last.kind}, context=context, order=order
        )
    return DecisionPage(decisions=decisions, next_cursor=next_cursor)
