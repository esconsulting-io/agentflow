"""Captured chat rate card for deterministic admission, settlement and recovery tests."""

from datetime import datetime, timezone
from decimal import Decimal

from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceRate, AttemptPriceSnapshot


def captured_chat_price_snapshot(*, ceiling: str = "0.25") -> AttemptPriceSnapshot:
    return AttemptPriceSnapshot(
        provider="openai",
        model_name="openai/gpt-5.4-mini",
        operation="chat_completion",
        currency="USD",
        pricing_source="openai-pricing",
        source_reference="rate-card-test",
        source_version="2026-09-01",
        source_effective_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        source_digest="b" * 64,
        request_dimensions={"service_tier": "default", "routing_mode": "direct"},
        rates=(
            AttemptPriceRate(
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("0.25"),
                rate_entry_id="rate-input",
            ),
            AttemptPriceRate(
                meter="output_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("2"),
                rate_entry_id="rate-output",
            ),
        ),
        conservative=True,
        ceiling_usd=Decimal(ceiling),
    )
