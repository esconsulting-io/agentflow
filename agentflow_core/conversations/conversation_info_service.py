"""Compact conversation-level metadata for the admin chat header."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

import sqlalchemy as sa

from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import visible_root_message_sql
from agentflow_core.usage_contracts.llm_usage_outbox import CURRENT_ACCOUNTING_CONTRACT_VERSION
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class ConversationInfo:
    conversation_id: str
    owner_user_id: str | None
    total_cost_usd: Decimal
    message_count: int
    tool_call_count: int
    artifact_count: int
    duration_seconds: int


async def get_conversation_info(
    conversation_id: str, *, session: AsyncSession | None = None
) -> ConversationInfo | None:
    """Return one conversation summary in one database query."""
    visible_message_predicate = visible_root_message_sql("part")
    statement = sa.text(
        f"""
        SELECT
            conversation.id AS conversation_id,
            conversation.owner_user_id,
            COALESCE((
                SELECT SUM(landed.total_cost_usd)
                FROM llm_usage_events landed
                WHERE landed.conversation_id = conversation.id
                  AND landed.accounting_contract_version = :accounting_contract_version
            ), 0) + COALESCE((
                SELECT SUM(pending.usage_total_cost_usd)
                FROM (
                    SELECT DISTINCT ON (queued.usage_event_key)
                        queued.usage_event_key,
                        queued.usage_tenant_name,
                        queued.usage_total_cost_usd
                    FROM persistence_outbox queued_row
                    JOIN persistence_outbox_llm_usage queued ON queued.outbox_id = queued_row.id
                    WHERE queued_row.handler = 'record_llm_usage'
                      AND queued.usage_event_key IS NOT NULL
                      AND queued.usage_total_cost_usd IS NOT NULL
                      AND queued_row.payload ->> 'conversation_id' = conversation.id
                      AND queued_row.payload ->> 'accounting_contract_version'
                          = CAST(:accounting_contract_version AS text)
                    ORDER BY queued.usage_event_key, queued_row.created_at, queued_row.id
                ) pending
                WHERE pending.usage_total_cost_usd IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1
                      FROM llm_usage_events landed
                      WHERE landed.tenant_name = pending.usage_tenant_name
                        AND landed.usage_event_key = pending.usage_event_key
                  )
            ), 0) + COALESCE((
                SELECT SUM(adjustment.amount_usd)
                FROM llm_usage_adjustments adjustment
                JOIN llm_usage_events landed ON landed.id = adjustment.usage_event_id
                WHERE landed.conversation_id = conversation.id
                  AND landed.accounting_contract_version = :accounting_contract_version
            ), 0) AS total_cost_usd,
            part_counts.message_count,
            part_counts.tool_call_count,
            (
                SELECT COUNT(*)
                FROM artifact_instances artifact
                WHERE artifact.conversation_id = conversation.id
                  AND artifact.draft_owner_call_id IS NULL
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
        """  # noqa: S608  # QRY-5[sql-builder]: visible_message_predicate is visible_root_message_sql() over a fixed alias
    )
    db = await get_database()
    async with session_scope(db, session) as read_session:
        row = (
            (
                await read_session.execute(
                    statement,
                    {
                        "conversation_id": conversation_id,
                        "accounting_contract_version": CURRENT_ACCOUNTING_CONTRACT_VERSION,
                    },
                )
            )
            .mappings()
            .one_or_none()
        )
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
