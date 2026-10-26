from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context, set_auth_principal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


@pytest.fixture(autouse=True)
def _clear_context():
    clear_context()
    set_auth_principal(
        authenticated_principal_fixture(user_id=canonical_test_user_id("auth0|alice"), tenant_name="usage-tenant")
    )
    yield
    clear_context()


def _raw_embedding_charge_plan(
    model: str,
    *,
    unit_price: Decimal = Decimal("0.000001"),
    receipt_authoritative: bool = False,
):
    from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
    from framework.llm.litellm_service import ProviderChargePlan

    effective_at = datetime(2026, 8, 22, tzinfo=timezone.utc)
    provider = model.split("/", 1)[0]
    rate_card = None
    if not receipt_authoritative:
        rate_card = ProviderRateCard(
            rate_card_id=f"rate-card-{provider}-embedding-test",
            billing_scope_id="billing-scope-test",
            provider=provider,
            source=f"{provider}-pricing",
            source_version="2026-08-22",
            currency="USD",
            effective_from=effective_at,
            entries=(
                ProviderRateEntry(
                    model=model,
                    operation="embedding",
                    meter="input_tokens",
                    unit="token",
                    unit_size=Decimal(1),
                    unit_price=unit_price,
                    dimensions={"service_tier": "default"},
                ),
            ),
        )
    return ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        provider=provider,
        operation="embedding",
        effective_at=effective_at,
        request_dimensions={},
        rate_card=rate_card,
    )


async def test_raw_embedding_usage_multiplies_decimal_rate_without_float_round_trip():
    from framework.llm.litellm_service import record_raw_embedding_usage

    response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=7, total_tokens=7))

    with patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock) as usage_event:
        await record_raw_embedding_usage(
            tenant_id="usage-tenant",
            context=None,
            model="direct/exact-embedding",
            response=response,
            duration_ms=12,
            charge_plan=_raw_embedding_charge_plan(
                "direct/exact-embedding",
                unit_price=Decimal("0.000000123456789"),
            ),
        )

    payload = usage_event.await_args.kwargs
    assert payload["input_cost_usd"] == Decimal("0.000000864197523")
    assert payload["total_cost_usd"] == Decimal("0.000000864197523")
    assert payload["execution_charge"].lines[0].unit_price == Decimal("0.000000123456789")
    assert payload["pricing_version"] == "2026-08-22"


async def test_raw_embedding_usage_prices_served_model_and_preserves_remap_identity():
    from framework.llm.litellm_service import record_raw_embedding_usage

    requested_model = "openai/embedding-latest"
    resolved_model = "openai/text-embedding-3-small"
    served_model = "openai/text-embedding-3-small-2026-08-01"
    response = SimpleNamespace(
        model="text-embedding-3-small-2026-08-01",
        id="embedding-response-evidence",
        usage=SimpleNamespace(prompt_tokens=7, total_tokens=7),
    )

    with patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock) as usage_event:
        await record_raw_embedding_usage(
            tenant_id="usage-tenant",
            context=None,
            model=resolved_model,
            requested_model_name=requested_model,
            resolved_model_name=resolved_model,
            response=response,
            duration_ms=12,
            charge_plan=_raw_embedding_charge_plan(
                served_model,
                unit_price=Decimal("0.0000002"),
            ),
        )

    payload = usage_event.await_args.kwargs
    assert payload["model"] == served_model
    assert payload["requested_model_name"] == requested_model
    assert payload["resolved_model_name"] == resolved_model
    assert payload["served_model_name"] == served_model
    assert payload["billing_provider"] == "openai"
    assert payload["total_cost_usd"] == Decimal("0.0000014")
    assert payload["execution_charge"].lines[0].unit_price == Decimal("0.0000002")
    assert payload["metadata"]["provider_response_model"] == "text-embedding-3-small-2026-08-01"
    assert payload["metadata"]["provider_response_id"] == "embedding-response-evidence"


async def test_raw_embedding_usage_fails_when_success_response_omits_billable_usage():
    from framework.llm.litellm_service import LLMUsageAccountingError, record_raw_embedding_usage

    response = SimpleNamespace(usage=None)

    with (
        patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock) as usage_event,
        pytest.raises(LLMUsageAccountingError, match="omitted billable token usage"),
    ):
        await record_raw_embedding_usage(
            tenant_id="usage-tenant",
            context=None,
            model="openai/text-embedding-3-small",
            response=response,
            duration_ms=12,
            charge_plan=_raw_embedding_charge_plan("openai/text-embedding-3-small"),
        )

    usage_event.assert_not_awaited()


async def test_raw_embedding_usage_requires_durable_enqueue_even_without_reservation():
    from framework.llm.litellm_service import LLMUsageAccountingError, record_raw_embedding_usage

    response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=7, total_tokens=7))

    with (
        patch(
            "framework.llm.litellm_service.record_llm_usage_event",
            new=AsyncMock(return_value=False),
        ),
        pytest.raises(LLMUsageAccountingError, match="could not be durably recorded"),
    ):
        await record_raw_embedding_usage(
            tenant_id="usage-tenant",
            context=None,
            model="openai/text-embedding-3-small",
            response=response,
            duration_ms=12,
            charge_plan=_raw_embedding_charge_plan("openai/text-embedding-3-small"),
        )


async def test_openrouter_embedding_without_lossless_receipt_fails_without_usage():
    from framework.llm.litellm_service import (
        ProviderCostReceiptMissingError,
        _BudgetReservationBundle,
        record_raw_embedding_usage,
    )

    response = SimpleNamespace(
        id="gen-embedding-1",
        request_id="req-embedding-1",
        usage=SimpleNamespace(prompt_tokens=11, total_tokens=11, cost=0.0000042),
    )
    reservations = _BudgetReservationBundle()

    with (
        patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock) as usage_event,
        pytest.raises(ProviderCostReceiptMissingError),
    ):
        await record_raw_embedding_usage(
            tenant_id="usage-tenant",
            context=None,
            model="openrouter/openai/text-embedding-3-small",
            response=response,
            duration_ms=12,
            budget_reservations=reservations,
            credential_version_reference="sha256:credential-version",
            metadata={"embedding_input_count": 1},
            charge_plan=_raw_embedding_charge_plan(
                "openrouter/openai/text-embedding-3-small",
                receipt_authoritative=True,
            ),
        )

    usage_event.assert_not_awaited()


async def test_openrouter_embedding_persists_exact_provider_receipt_total():
    from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
    from framework.llm.litellm_service import record_raw_embedding_usage

    response = SimpleNamespace(
        id="gen-embedding-2",
        usage=SimpleNamespace(prompt_tokens=11, total_tokens=11, cost="0.0000042000000007"),
    )

    with patch(
        "framework.llm.litellm_service._enqueue_llm_usage_event_payload",
        new=AsyncMock(return_value=True),
    ) as enqueue_usage:
        await record_raw_embedding_usage(
            tenant_id="usage-tenant",
            context=None,
            model="openrouter/openai/text-embedding-3-small",
            response=response,
            duration_ms=12,
            charge_plan=_raw_embedding_charge_plan(
                "openrouter/openai/text-embedding-3-small",
                receipt_authoritative=True,
            ),
        )

    payload = LlmUsageOutboxPayload.decode(enqueue_usage.await_args.kwargs["payload"])
    assert payload.input_cost_usd == Decimal(0)
    assert payload.total_cost_usd == Decimal("0.0000042000000007")
    assert payload.execution_charge is not None
    assert payload.execution_charge.source == "provider_receipt"
    assert payload.pricing_basis["provider_reported_cost_source"] == "usage.cost"
