"""Transactional writer for immutable LLM usage events."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import sqlalchemy as sa

from framework.billing.llm_usage_outbox import CURRENT_ACCOUNTING_CONTRACT_VERSION, LlmUsageOutboxPayload
from framework.logging.enhanced_logger import get_logger
from framework.services.outbox_service import TerminalOutboxError

logger = get_logger()


class LlmUsageEventConflict(TerminalOutboxError):
    """A usage idempotency key was reused for a different provider attempt.

    Terminal, not retryable: the key already names a durable, immutable row,
    so no amount of retrying can land the divergent payload. The charge was
    recorded exactly once — the divergence itself is the operator signal.
    """


async def insert_llm_usage_event_in_session(
    session: Any,
    usage_event: LlmUsageOutboxPayload,
) -> bool:
    """Insert one immutable event, returning false for an identical retry."""

    # Decoding old queued payloads preserves their evidence; it does not make
    # them admissible to the post-cutover ledger. Park them through the existing
    # terminal-outbox policy instead of retrying a permanent CHECK violation.
    # Never manufacture the missing charge envelope or release reservations.
    if usage_event.accounting_contract_version != CURRENT_ACCOUNTING_CONTRACT_VERSION:
        raise TerminalOutboxError(
            "Legacy LLM usage requires operator reconciliation; "
            "the current ledger requires accounting_contract_version=1. Original payload retained."
        )

    params = usage_event.sql_bind_projection()
    columns = list(params)
    json_columns = {
        "metadata",
        "pricing_basis",
        "billable_line_items",
        "price_snapshot",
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
                SELECT budget_period_start, budget_operation_id, total_cost_usd,
                       usage_event_digest, charge_digest, installation_id, billing_scope_id,
                       credential_version_id, rate_card_id, accounting_contract_version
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
    expected_cost = Decimal(str(usage_event.total_cost_usd))
    expected_charge_digest = usage_event.execution_charge.digest if usage_event.execution_charge is not None else None
    identity_fields = ("installation_id", "billing_scope_id", "credential_version_id", "rate_card_id")
    if (
        existing is None
        or existing["budget_period_start"] != expected_period
        or str(existing["budget_operation_id"]) != str(expected_operation)
        or Decimal(existing["total_cost_usd"]) != expected_cost
        or existing["usage_event_digest"] != usage_event.usage_event_digest
        or existing["charge_digest"] != expected_charge_digest
        or existing["accounting_contract_version"] != usage_event.accounting_contract_version
        or any(existing[field_name] != params.get(field_name) for field_name in identity_fields)
    ):
        logger.error(
            f"Usage event key {usage_event.usage_event_key!r} is bound to a divergent durable charge",
            event="llm_usage.event_digest_divergence",
            data={
                "tenant_name": usage_event.tenant_name,
                "usage_event_key": usage_event.usage_event_key,
                "queued_usage_event_digest": usage_event.usage_event_digest,
                "durable_usage_event_digest": None if existing is None else existing["usage_event_digest"],
                "queued_charge_digest": expected_charge_digest,
                "durable_charge_digest": None if existing is None else existing["charge_digest"],
                "queued_total_cost_usd": str(expected_cost),
                "durable_total_cost_usd": None if existing is None else str(existing["total_cost_usd"]),
            },
        )
        raise LlmUsageEventConflict(
            f"usage_event_key {usage_event.usage_event_key!r} is already bound to another outcome"
        )
    return False


__all__ = ["LlmUsageEventConflict", "insert_llm_usage_event_in_session"]
