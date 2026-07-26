"""Compact conversation-level metadata for the admin chat header."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

import sqlalchemy as sa

from framework.database.connection import get_database
from framework.database.migration_models import visible_root_message_sql


@dataclass(frozen=True)
class ConversationInfo:
    conversation_id: str
    owner_user_id: str | None
    total_cost_usd: Decimal
    message_count: int
    tool_call_count: int
    artifact_count: int
    duration_seconds: int


async def get_conversation_info(conversation_id: str) -> ConversationInfo | None:
    """Return one conversation summary in one database query."""
    visible_message_predicate = visible_root_message_sql("part")
    statement = sa.text(
        f"""
        SELECT
            conversation.id AS conversation_id,
            conversation.owner_user_id,
            conversation.total_cost_usd + COALESCE((
                SELECT SUM(pending.usage_total_cost_usd)
                FROM persistence_outbox pending
                WHERE pending.handler = 'record_llm_usage'
                  AND pending.usage_event_key IS NOT NULL
                  AND pending.usage_total_cost_usd IS NOT NULL
                  AND pending.payload ->> 'conversation_id' = conversation.id
                  AND NOT EXISTS (
                      SELECT 1
                      FROM llm_usage_events landed
                      WHERE landed.tenant_name = pending.usage_tenant_name
                        AND landed.usage_event_key = pending.usage_event_key
                  )
            ), 0) AS total_cost_usd,
            part_counts.message_count,
            part_counts.tool_call_count,
            (
                SELECT COUNT(*)
                FROM artifact_instances artifact
                WHERE artifact.conversation_id = conversation.id
            ) AS artifact_count,
            GREATEST(
                FLOOR(EXTRACT(EPOCH FROM (part_counts.ended_at - part_counts.started_at))),
                0
            )::BIGINT AS duration_seconds
        FROM conversations conversation
        CROSS JOIN LATERAL (
            SELECT
                COUNT(*) FILTER (WHERE {visible_message_predicate}) AS message_count,
                COUNT(*) FILTER (
                    WHERE part.replaced_at IS NULL
                      AND part.part_type = 'tool_request'
                ) AS tool_call_count,
                MIN(part.started_at) AS started_at,
                MAX(COALESCE(part.completed_at, part.started_at)) AS ended_at
            FROM conversation_parts part
            WHERE part.conversation_id = conversation.id
        ) part_counts
        WHERE conversation.id = :conversation_id
        """
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        row = (await session.execute(statement, {"conversation_id": conversation_id})).mappings().one_or_none()
    if row is None:
        return None
    return ConversationInfo(
        conversation_id=row["conversation_id"],
        owner_user_id=row["owner_user_id"],
        total_cost_usd=row["total_cost_usd"],
        message_count=row["message_count"],
        tool_call_count=row["tool_call_count"],
        artifact_count=row["artifact_count"],
        duration_seconds=row["duration_seconds"],
    )
