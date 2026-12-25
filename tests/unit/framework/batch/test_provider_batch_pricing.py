"""Characterization of the provider-receipt and zero-charge breakdowns of terminal provider batches."""

from __future__ import annotations

from decimal import Decimal

import pytest

from agentflow_core.batch.provider_batch_pricing import _provider_receipt_breakdown, _provider_zero_charge_breakdown
from agentflow_core.batch.provider_batches import ProviderBatchError
from agentflow_core.llm.billing.provider_receipts import ProviderCostReceipt


def test_provider_receipt_breakdown_bills_the_reported_total_as_one_batch_line() -> None:
    receipt = ProviderCostReceipt(total_cost_usd=Decimal("1.25"), source="xai_batch", reference="batch-1")

    breakdown = _provider_receipt_breakdown(receipt, model="xai/grok-4", provider="xai")

    charge = breakdown["execution_charge"]
    assert charge.source == "provider_receipt"
    assert charge.source_reference == "batch-1"
    assert charge.total == Decimal("1.25")
    assert [(line.meter, line.amount, line.dimensions) for line in charge.lines] == [
        ("provider_batch_total", Decimal("1.25"), {"model": "xai/grok-4", "provider": "xai", "service_tier": "batch"})
    ]
    assert breakdown["total_cost_usd"] == Decimal("1.25")
    assert breakdown["input_cost_usd"] == breakdown["output_cost_usd"] == Decimal(0)
    assert breakdown["pricing_version"] == "provider-receipt:xai_batch"
    assert breakdown["pricing_basis"] == {
        "request_cost_status": "complete",
        "cost_source": "provider_reported_total",
        "provider_reported_cost_source": "xai_batch",
        "provider_reported_receipt_reference": "batch-1",
        "service_tier": "batch",
        "service_tier_pricing": "provider_reported",
    }


def test_provider_receipt_breakdown_references_the_source_without_a_receipt_reference() -> None:
    receipt = ProviderCostReceipt(total_cost_usd=Decimal("0.5"), source="xai_batch")

    breakdown = _provider_receipt_breakdown(receipt, model="m", provider="other")

    assert breakdown["execution_charge"].source_reference == "xai_batch"
    assert breakdown["pricing_basis"]["service_tier"] is None


def test_provider_zero_charge_breakdown_is_proven_by_the_exact_provider_batch_id() -> None:
    breakdown = _provider_zero_charge_breakdown(
        "job-1", {"provider_batch_id": "batch-9"}, model="openai/gpt-4o", provider="openai"
    )

    charge = breakdown["execution_charge"]
    assert charge.source == "provider_receipt"
    assert charge.source_reference == "batch-9"
    assert charge.total == Decimal(0)
    assert breakdown["total_cost_usd"] == Decimal(0)
    assert breakdown["pricing_version"] == "provider-proof:terminal-results"
    assert breakdown["pricing_basis"] == {
        "request_cost_status": "complete",
        "cost_source": "provider_zero_charge_proof",
        "provider_cost_basis": "complete_terminal_item_results",
        "provider_cost_scope": "batch",
        "service_tier": "batch",
    }


@pytest.mark.parametrize("provider_batch_id", [None, "", " batch-9", 7])
def test_provider_zero_charge_breakdown_rejects_an_inexact_provider_batch_id(provider_batch_id: object) -> None:
    with pytest.raises(ProviderBatchError, match="job-1 has no exact provider batch id"):
        _provider_zero_charge_breakdown(
            "job-1", {"provider_batch_id": provider_batch_id}, model="openai/gpt-4o", provider="openai"
        )
