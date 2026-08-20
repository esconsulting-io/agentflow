"""Transactional writer for immutable LLM usage events."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import sqlalchemy as sa

from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload


class LlmUsageEventConflict(RuntimeError):
    """A usage idempotency key was reused for a different provider attempt."""


_COST_QUANTUM = Decimal("0.00000001")


async def insert_llm_usage_event_in_session(
    session: Any,
    usage_event: LlmUsageOutboxPayload,
) -> bool:
    """Insert one immutable event, returning false for an identical retry."""

    params = usage_event.sql_bind_projection()
    columns = list(params)
    json_columns = {
        "metadata",
        "pricing_basis",
        "budget_reporting_lineage",
        "budget_context_snapshot",
    }
    values_sql = ", ".join(
        f"CAST(:{column} AS jsonb)" if column in json_columns else f":{column}" for column in columns
    )
    inserted = await session.execute(
        sa.text(
            f"INSERT INTO llm_usage_events ({', '.join(columns)}) VALUES ({values_sql}) "
            "ON CONFLICT (usage_event_key) WHERE usage_event_key IS NOT NULL "
            "DO NOTHING RETURNING usage_event_key"
        ),
        params,
    )
    if inserted.scalar_one_or_none() is not None:
        return True

    existing = (
        (
            await session.execute(
                sa.text(
                    """
                SELECT budget_period_start, budget_operation_id, total_cost_usd
                FROM llm_usage_events
                WHERE tenant_name = :tenant_name AND usage_event_key = :usage_event_key
                """
                ),
                {
                    "tenant_name": usage_event.tenant_name,
                    "usage_event_key": usage_event.usage_event_key,
                },
            )
        )
        .mappings()
        .one_or_none()
    )
    expected_period = params.get("budget_period_start")
    expected_operation = params.get("budget_operation_id")
    expected_cost = Decimal(str(usage_event.total_cost_usd)).quantize(
        _COST_QUANTUM,
        rounding=ROUND_HALF_UP,
    )
    if (
        existing is None
        or existing["budget_period_start"] != expected_period
        or str(existing["budget_operation_id"]) != str(expected_operation)
        or Decimal(existing["total_cost_usd"]) != expected_cost
    ):
        raise LlmUsageEventConflict(
            f"usage_event_key {usage_event.usage_event_key!r} is already bound to another outcome"
        )
    return False


__all__ = ["LlmUsageEventConflict", "insert_llm_usage_event_in_session"]
