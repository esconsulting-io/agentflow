from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.llm_usage_writer import LlmUsageEventConflict, insert_llm_usage_event_in_session

pytestmark = pytest.mark.unit


def _usage_event(charge_digest: str) -> LlmUsageOutboxPayload:
    return LlmUsageOutboxPayload.decode(
        {
            "usage_event_key": "usage-same-key",
            "tenant_name": "tenant-a",
            "provider": "openai",
            "model_name": "openai/gpt-5.4",
            # Receipt-authoritative charges are exact only at the provider's
            # reported line-item granularity; do not invent a token-bucket
            # allocation for the same total.
            "input_cost_usd": "0",
            "output_cost_usd": "0",
            "cached_cost_usd": "0",
            "cache_write_cost_usd": "0",
            "total_cost_usd": "0.003",
            "pricing_version": "rate-card-v1",
            "pricing_basis": {},
            "success": True,
            "metadata": {},
            "billable_line_items": [
                {
                    "meter": "provider_request_total",
                    "quantity": "1",
                    "unit": "request",
                    "unit_size": "1",
                    "unit_price": "0.003",
                    "amount": "0.003",
                    "rate_entry_id": None,
                    "dimensions": {},
                }
            ],
            "charge_source": "provider_receipt",
            "charge_currency": "USD",
            "charge_source_reference": "generation-1",
            "charge_digest": charge_digest,
            "installation_id": "installation-primary",
            "billing_scope_id": "scope-openai-platform",
            "credential_version_id": "credential-v3",
            "accounting_contract_version": 1,
        }
    )


class _ScalarResult:
    def __init__(self, value: str | None) -> None:
        self._value = value

    def scalar_one_or_none(self) -> str | None:
        return self._value


class _MappingResult:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def mappings(self) -> _MappingResult:
        return self

    def one_or_none(self) -> dict[str, Any] | None:
        return self._row


class _RetrySession:
    def __init__(self, existing: dict[str, Any]) -> None:
        self._existing = existing
        self.calls = 0

    async def execute(self, _statement: object, _params: dict[str, Any]) -> object:
        self.calls += 1
        if self.calls == 1:
            return _ScalarResult(None)
        return _MappingResult(self._existing)


@pytest.mark.asyncio
async def test_retry_with_same_total_but_different_charge_digest_is_a_conflict() -> None:
    usage_event = _usage_event("0b6745d19871dc9de39ecafac7a87a112e22c524c2a15ee474e15db9e361095f")
    session = _RetrySession(
        {
            "budget_period_start": None,
            "budget_operation_id": None,
            "total_cost_usd": Decimal("0.003"),
            "usage_event_digest": usage_event.usage_event_digest,
            "charge_digest": "different-charge-plan",
            "installation_id": "installation-primary",
            "billing_scope_id": "scope-openai-platform",
            "credential_version_id": "credential-v3",
            "rate_card_id": None,
            "accounting_contract_version": 1,
        }
    )

    with pytest.raises(LlmUsageEventConflict, match="already bound"):
        await insert_llm_usage_event_in_session(session, usage_event)


@pytest.mark.asyncio
async def test_retry_with_identical_charge_digest_is_idempotent() -> None:
    usage_event = _usage_event("0b6745d19871dc9de39ecafac7a87a112e22c524c2a15ee474e15db9e361095f")
    session = _RetrySession(
        {
            "budget_period_start": None,
            "budget_operation_id": None,
            "total_cost_usd": Decimal("0.003"),
            "usage_event_digest": usage_event.usage_event_digest,
            "charge_digest": usage_event.execution_charge.digest,
            "installation_id": "installation-primary",
            "billing_scope_id": "scope-openai-platform",
            "credential_version_id": "credential-v3",
            "rate_card_id": None,
            "accounting_contract_version": 1,
        }
    )

    assert await insert_llm_usage_event_in_session(session, usage_event) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field_name", "different_value"),
    [
        ("installation_id", "installation-secondary"),
        ("billing_scope_id", "scope-openai-byo"),
        ("credential_version_id", "credential-v4"),
        ("rate_card_id", "unexpected-rate-card"),
    ],
)
async def test_retry_with_different_billing_identity_is_a_conflict(
    field_name: str,
    different_value: str,
) -> None:
    usage_event = _usage_event("0b6745d19871dc9de39ecafac7a87a112e22c524c2a15ee474e15db9e361095f")
    existing = {
        "budget_period_start": None,
        "budget_operation_id": None,
        "total_cost_usd": Decimal("0.003"),
        "usage_event_digest": usage_event.usage_event_digest,
        "charge_digest": usage_event.execution_charge.digest,
        "installation_id": "installation-primary",
        "billing_scope_id": "scope-openai-platform",
        "credential_version_id": "credential-v3",
        "rate_card_id": None,
        "accounting_contract_version": 1,
    }
    existing[field_name] = different_value

    with pytest.raises(LlmUsageEventConflict, match="already bound"):
        await insert_llm_usage_event_in_session(_RetrySession(existing), usage_event)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field_name", "different_value"),
    [
        ("model_name", "openai/gpt-5.4-mini"),
        ("input_tokens", 99),
        ("operation_name", "responses"),
    ],
)
async def test_retry_with_different_immutable_event_fact_is_a_conflict(
    field_name: str,
    different_value: object,
) -> None:
    usage_event = _usage_event("0b6745d19871dc9de39ecafac7a87a112e22c524c2a15ee474e15db9e361095f")
    conflicting_event = LlmUsageOutboxPayload.decode(
        {**usage_event.to_payload(), field_name: different_value, "usage_event_digest": None}
    )
    existing = {
        "budget_period_start": None,
        "budget_operation_id": None,
        "total_cost_usd": Decimal("0.003"),
        "usage_event_digest": usage_event.usage_event_digest,
        "charge_digest": usage_event.execution_charge.digest,
        "installation_id": "installation-primary",
        "billing_scope_id": "scope-openai-platform",
        "credential_version_id": "credential-v3",
        "rate_card_id": None,
        "accounting_contract_version": 1,
    }

    with pytest.raises(LlmUsageEventConflict, match="already bound"):
        await insert_llm_usage_event_in_session(_RetrySession(existing), conflicting_event)


@pytest.mark.asyncio
async def test_retry_cannot_cross_accounting_contract_versions() -> None:
    usage_event = _usage_event("0b6745d19871dc9de39ecafac7a87a112e22c524c2a15ee474e15db9e361095f")
    existing = {
        "budget_period_start": None,
        "budget_operation_id": None,
        "total_cost_usd": Decimal("0.003"),
        "usage_event_digest": usage_event.usage_event_digest,
        "charge_digest": usage_event.execution_charge.digest,
        "installation_id": "installation-primary",
        "billing_scope_id": "scope-openai-platform",
        "credential_version_id": "credential-v3",
        "rate_card_id": None,
        "accounting_contract_version": 0,
    }

    with pytest.raises(LlmUsageEventConflict, match="already bound"):
        await insert_llm_usage_event_in_session(_RetrySession(existing), usage_event)


def test_usage_event_conflict_is_terminal_so_the_outbox_stops_retrying() -> None:
    """The durable row is immutable, so retrying the divergent payload is futile."""
    from framework.services.outbox_service import TerminalOutboxError

    assert issubclass(LlmUsageEventConflict, TerminalOutboxError)
