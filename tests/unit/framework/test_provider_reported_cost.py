from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _receipt_charge_plan(model: str):
    from framework.billing.provider_receipts import provider_for_model
    from framework.llm.litellm_service import ProviderChargePlan

    return ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        provider=provider_for_model(model) or model.split("/", 1)[0],
        operation="chat_completion",
        effective_at=datetime(2026, 8, 22, tzinfo=timezone.utc),
        request_dimensions={},
    )


def _catalog_only_rate_card_plan():
    from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
    from framework.llm.litellm_service import ProviderChargePlan

    model = "openai/catalog-only-runtime-model"
    effective_at = datetime(2026, 8, 23, tzinfo=timezone.utc)
    rates = {
        "input_tokens": "0.000001",
        "output_tokens": "0.000002",
        "cached_input_tokens": "0.0000001",
        "cache_write_input_tokens": "0.000001",
    }
    card = ProviderRateCard(
        rate_card_id="prc_openai_catalog_only_runtime",
        billing_scope_id=None,
        provider="openai",
        source="openai_pricing",
        source_version="2026-08-23",
        currency="USD",
        effective_from=effective_at,
        entries=tuple(
            ProviderRateEntry(
                model=model,
                operation="chat_completion",
                meter=meter,
                unit="token",
                unit_size=Decimal(1),
                unit_price=Decimal(rate),
            )
            for meter, rate in rates.items()
        ),
    )
    return ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        provider="openai",
        operation="chat_completion",
        effective_at=effective_at,
        request_dimensions={},
        rate_card=card,
    )


def test_non_stream_rate_card_accounting_canonicalizes_catalog_only_bare_served_model() -> None:
    from framework.llm import litellm_service

    breakdown, failed = litellm_service._cost_breakdown_for_exact_model(
        model_name="catalog-only-runtime-model",
        requested_model_name="openai/catalog-only-runtime-model",
        input_tokens=10,
        output_tokens=5,
        cached_tokens=0,
        cache_write_tokens=0,
        service_tier=None,
        charge_plan=_catalog_only_rate_card_plan(),
    )

    assert failed is False
    assert breakdown is not None
    assert breakdown["pricing_basis"]["model_name"] == "openai/catalog-only-runtime-model"
    assert breakdown["total_cost_usd"] == Decimal("0.000020")


def test_runtime_rate_card_accounting_rejects_ambiguous_registered_variant() -> None:
    from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
    from framework.llm import litellm_service
    from framework.llm.litellm_service import ProviderChargePlan

    effective_at = datetime(2026, 8, 23, tzinfo=timezone.utc)
    models = ("openai/gpt-5.4-mini", "openai/gpt-5.4-mini-2026-03-17")
    card = ProviderRateCard(
        rate_card_id="prc_openai_ambiguous_runtime_variant",
        billing_scope_id=None,
        provider="openai",
        source="openai_pricing",
        source_version="2026-08-23",
        currency="USD",
        effective_from=effective_at,
        entries=tuple(
            ProviderRateEntry(
                model=model,
                operation="chat_completion",
                meter="input_tokens",
                unit="token",
                unit_size=Decimal(1),
                unit_price=Decimal("0.000001"),
            )
            for model in models
        ),
    )
    plan = ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        provider="openai",
        operation="chat_completion",
        effective_at=effective_at,
        request_dimensions={},
        rate_card=card,
    )

    with pytest.raises(litellm_service.ModelPricingMissingError, match="gpt-5.4-mini-2026-03-17"):
        litellm_service._rate_card_accounting_model_name(
            "gpt-5.4-mini-2026-03-17",
            charge_plan=plan,
        )


@pytest.mark.asyncio
async def test_probe_accounting_records_catalog_only_bare_served_model_canonically() -> None:
    from framework.llm import litellm_service

    response = SimpleNamespace(
        model="catalog-only-runtime-model",
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )
    with patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock) as record_usage:
        record_usage.return_value = True
        await litellm_service.record_raw_chat_completion_usage(
            tenant_id="tenant-a",
            context=None,
            model="openai/catalog-only-runtime-model",
            response=response,
            duration_ms=10,
            charge_plan=_catalog_only_rate_card_plan(),
        )

    recorded = record_usage.await_args.kwargs
    assert recorded["model"] == "openai/catalog-only-runtime-model"
    assert recorded["served_model_name"] == "openai/catalog-only-runtime-model"
    assert recorded["total_cost_usd"] == Decimal("0.000020")


@pytest.mark.asyncio
async def test_stream_accounting_records_catalog_only_bare_served_model_canonically() -> None:
    from framework.llm import litellm_service
    from framework.llm.litellm_service import _StreamUsageTokens

    service = litellm_service.LiteLLMService.__new__(litellm_service.LiteLLMService)
    service.enable_cost_tracking = True
    service.enable_token_counting = True
    service._extract_stream_usage_tokens = AsyncMock(return_value=_StreamUsageTokens(10, 5, 0, 0, 0, 0, False, 0, True))
    with (
        patch("framework.llm.litellm_service._record_llm_usage_event", new_callable=AsyncMock) as record_usage,
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
    ):
        await service._record_stream_usage_accounting(
            response_metadata={"_usage": {"provider_usage": {"prompt_tokens": 10, "completion_tokens": 5}}},
            last_chunk_usage=None,
            messages=[],
            collected_content=["ok"],
            collected_reasoning=[],
            tool_call_slots={},
            model="openai/catalog-only-runtime-model",
            observed_model="catalog-only-runtime-model",
            context=None,
            reasoning_effort=None,
            requested_service_tier=None,
            actual_service_tier=None,
            provider_reported_service_tier=None,
            llmobs_operation="chat_completion",
            tenant_id="tenant-a",
            completed=True,
            stream_error_type=None,
            stream_start=0.0,
            first_token_time=None,
            charge_plan=_catalog_only_rate_card_plan(),
        )

    recorded = record_usage.await_args.kwargs
    assert recorded["model"] == "openai/catalog-only-runtime-model"
    assert recorded["served_model_name"] == "openai/catalog-only-runtime-model"
    assert recorded["total_cost_usd"] == Decimal("0.000020")


def test_openrouter_receipt_prefers_exact_header_over_float_usage_cost():
    from framework.billing.provider_receipts import provider_cost_receipt

    result = SimpleNamespace(
        _hidden_params={"additional_headers": {"llm_provider-x-litellm-response-cost": "0.0001234567890123456789"}}
    )

    receipt = provider_cost_receipt(
        requested_model_name="openrouter/openai/gpt-5.4-nano",
        result=result,
        usage={"cost": 0.0001234567890123456789},
    )

    assert receipt is not None
    assert receipt.total_cost_usd == Decimal("0.0001234567890123456789")
    assert receipt.source == "response_header"


@pytest.mark.parametrize(
    "usage",
    [
        {"cost": True},
        {"cost": "NaN"},
        {"cost": "-1"},
    ],
)
def test_openrouter_receipt_rejects_invalid_usage_cost(usage):
    from framework.billing.provider_receipts import InvalidProviderCostReceiptError, provider_cost_receipt

    with pytest.raises(InvalidProviderCostReceiptError, match="usage.cost"):
        provider_cost_receipt(
            requested_model_name="openrouter/openai/gpt-5.4-nano",
            usage=usage,
        )


def test_openrouter_float_usage_cost_is_not_exact():
    from framework.billing.provider_receipts import provider_cost_receipt

    assert (
        provider_cost_receipt(
            requested_model_name="openrouter/openai/gpt-5.4-nano",
            usage={"cost": 0.000123},
        )
        is None
    )


def test_real_pinned_litellm_openrouter_transform_preserves_exact_receipt():
    import httpx
    from litellm.llms.openai.chat.gpt_transformation import OpenAIGPTConfig
    from litellm.llms.openrouter.chat.transformation import OpenrouterConfig

    from framework.billing.openrouter_exact_receipt_adapter import install_openrouter_exact_receipt_adapter
    from framework.billing.provider_receipts import provider_cost_receipt

    install_openrouter_exact_receipt_adapter()
    raw_response = httpx.Response(
        200,
        content=(
            b'{"id":"generation-precision-boundary","choices":[],"usage":{"cost":0.00012345678901234567890123456789}}'
        ),
    )
    transformed = SimpleNamespace(_hidden_params={})

    with patch.object(OpenAIGPTConfig, "transform_response", return_value=transformed):
        result = OpenrouterConfig().transform_response(
            model="openai/gpt-5.4-nano",
            raw_response=raw_response,
            model_response=transformed,
            logging_obj=MagicMock(),
            request_data={},
            messages=[],
            optional_params={},
            litellm_params={},
            encoding=MagicMock(),
        )

    coerced = result._hidden_params["additional_headers"]["llm_provider-x-litellm-response-cost"]
    assert type(coerced) is float
    receipt = provider_cost_receipt(
        requested_model_name="openrouter/openai/gpt-5.4-nano",
        result=result,
        usage={"cost": coerced},
    )
    assert receipt is not None
    assert receipt.total_cost_usd == Decimal("0.00012345678901234567890123456789")


def test_openrouter_receipt_rejects_conflicting_exact_sources():
    from framework.billing.provider_receipts import InvalidProviderCostReceiptError, provider_cost_receipt

    result = SimpleNamespace(_hidden_params={"additional_headers": {"llm_provider-x-litellm-response-cost": "0.002"}})

    with pytest.raises(InvalidProviderCostReceiptError, match="conflicting"):
        provider_cost_receipt(
            requested_model_name="openrouter/openai/gpt-5.4-nano",
            result=result,
            usage={"cost": "0.001"},
        )


def test_real_pinned_litellm_xai_usage_preserves_exact_ticks():
    from litellm.types.utils import ModelResponse

    from framework.billing.provider_receipts import provider_cost_receipt

    response = ModelResponse(
        id="xai-generation-1",
        model="grok-4",
        choices=[
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
        usage={
            "prompt_tokens": 11,
            "completion_tokens": 7,
            "total_tokens": 18,
            "cost_in_usd_ticks": 123_456_789,
        },
    )

    receipt = provider_cost_receipt(requested_model_name="xai/grok-4", result=response)

    assert receipt is not None
    assert receipt.total_cost_usd == Decimal("0.0123456789")
    assert receipt.source == "usage.cost_in_usd_ticks"


def test_persisted_provider_request_snapshot_removes_all_secret_values():
    from framework.llm.litellm_service import _provider_request_snapshot

    secret = "sk-provider-secret-1234567890"  # pragma: allowlist secret
    snapshot = _provider_request_snapshot(
        {
            "api_key": secret,
            "headers": {"Authorization": f"Bearer {secret}", "x-request-id": "request-123"},
            "api_base": f"https://example.test/v1?api_key={secret}",
            "model": "openrouter/poolside/laguna-s-2.1",
        }
    )

    assert "api_key" not in snapshot
    assert "Authorization" not in snapshot["headers"]
    assert secret not in str(snapshot)
    assert snapshot["headers"]["x-request-id"] == "request-123"


def test_xai_receipt_rejects_conflicting_raw_and_adapted_ticks():
    from framework.billing.provider_receipts import InvalidProviderCostReceiptError, provider_cost_receipt

    result = SimpleNamespace(
        usage=SimpleNamespace(cost_in_usd_ticks=100),
        _hidden_params={"original_response": {"usage": {"cost_in_usd_ticks": 101}}},
    )

    with pytest.raises(InvalidProviderCostReceiptError, match="conflicting"):
        provider_cost_receipt(requested_model_name="xai/grok-4", result=result)


def test_openrouter_cost_breakdown_uses_requested_route_and_exact_receipt():
    from framework.llm import litellm_service

    def _fake_compute_cost(*, model_name, **_kwargs):
        assert model_name == "openrouter/openai/gpt-5.4-nano"
        return {
            "input_cost_usd": 0.0002,
            "output_cost_usd": 0.00125,
            "cached_cost_usd": 0.0,
            "cache_write_cost_usd": 0.0,
            "total_cost_usd": 0.00145,
            "pricing_version": "test",
            "pricing_basis": {"model": model_name},
        }

    with patch("framework.llm.litellm_service.compute_cost", side_effect=_fake_compute_cost):
        breakdown, failed = litellm_service._cost_breakdown_for_exact_model(
            model_name="openai/gpt-5.4-nano",
            requested_model_name="openrouter/openai/gpt-5.4-nano",
            input_tokens=1000,
            output_tokens=1000,
            cached_tokens=0,
            cache_write_tokens=0,
            service_tier=None,
            usage={"cost": "0.00145"},
        )

    assert failed is False
    assert breakdown is not None
    assert breakdown["total_cost_usd"] == Decimal("0.00145")
    assert breakdown["pricing_basis"]["model_name"] == "openrouter/openai/gpt-5.4-nano"
    assert breakdown["pricing_basis"]["router_provider"] == "openrouter"
    assert breakdown["pricing_basis"]["requested_model_name"] == "openrouter/openai/gpt-5.4-nano"
    assert breakdown["pricing_basis"]["observed_provider_model_name"] == "openai/gpt-5.4-nano"
    assert "cost_accounting_fallback" not in breakdown["pricing_basis"]


def test_openrouter_pricing_basis_records_provider_reported_cost_source():
    from framework.llm import litellm_service

    result = SimpleNamespace(
        _hidden_params={
            "additional_headers": {
                "llm_provider-x-litellm-response-cost": "0.000123",
                "x-generation-id": "generation-123",
            }
        }
    )

    basis = litellm_service._annotate_openrouter_pricing_basis(
        {"model": "openrouter/openai/gpt-5.4-nano"},
        requested_model_name="openrouter/openai/gpt-5.4-nano",
        observed_model_name="openai/gpt-5.4-nano",
        result=result,
    )

    assert basis["openrouter_reported_cost_usd"] == "0.000123"
    assert basis["provider_reported_cost_source"] == "response_header"
    assert basis["openrouter_generation_id"] == "generation-123"


@pytest.mark.parametrize(
    ("requested_model", "observed_model", "usage", "reported_total", "source"),
    [
        (
            "openrouter/openai/gpt-5.4-nano",
            "openai/gpt-5.4-nano",
            {"cost": "0.000123456789"},
            Decimal("0.000123456789"),
            "usage.cost",
        ),
        (
            "xai/grok-4",
            "xai/grok-4",
            {"cost_in_usd_ticks": 42_000_000},
            Decimal("0.0042"),
            "usage.cost_in_usd_ticks",
        ),
    ],
)
def test_provider_reported_cost_is_authoritative_for_request_total(
    requested_model: str,
    observed_model: str,
    usage: dict[str, object],
    reported_total: Decimal,
    source: str,
):
    from framework.llm import litellm_service

    def _fake_compute_cost(*, model_name, **_kwargs):
        expected_model = requested_model if requested_model.startswith("openrouter/") else observed_model
        assert model_name == expected_model
        return {
            "input_cost_usd": 0.001,
            "output_cost_usd": 0.002,
            "cached_cost_usd": 0.0005,
            "cache_write_cost_usd": 0.00025,
            "total_cost_usd": 0.00375,
            "pricing_version": "test",
            "pricing_basis": {"model": model_name},
        }

    with patch("framework.llm.litellm_service.compute_cost", side_effect=_fake_compute_cost):
        breakdown, failed = litellm_service._cost_breakdown_for_exact_model(
            model_name=observed_model,
            requested_model_name=requested_model,
            input_tokens=1000,
            output_tokens=1000,
            cached_tokens=500,
            cache_write_tokens=250,
            service_tier=None,
            usage=usage,
        )

    assert failed is False
    assert breakdown is not None
    assert breakdown["total_cost_usd"] == reported_total
    component_total = sum(
        (
            breakdown[field]
            for field in ("input_cost_usd", "output_cost_usd", "cached_cost_usd", "cache_write_cost_usd")
        ),
        Decimal(0),
    )
    assert component_total == 0
    assert breakdown["pricing_basis"]["provider_reported_cost_source"] == source
    assert breakdown["execution_charge"].total == reported_total


@pytest.mark.parametrize(
    ("model", "usage"),
    [
        ("openrouter/provider/model-without-token-table", {"cost": "0.0007"}),
        ("xai/model-without-token-table", {"cost_in_usd_ticks": 7_000_000}),
    ],
)
def test_exact_receipt_without_local_rate_table_persists_authoritative_total(model, usage):
    from framework.llm import litellm_service

    with patch("framework.llm.litellm_service.compute_cost", side_effect=KeyError("no local rate")):
        breakdown, failed = litellm_service._cost_breakdown_for_exact_model(
            model_name=model,
            requested_model_name=model,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=0,
            cache_write_tokens=0,
            service_tier=None,
            usage=usage,
        )

    assert failed is False
    assert breakdown is not None
    assert breakdown["total_cost_usd"] == Decimal("0.0007")
    assert breakdown["output_cost_usd"] == 0
    assert breakdown["pricing_basis"]["pricing_source"] == "provider_receipt"
    assert breakdown["pricing_basis"]["request_cost_status"] == "complete"
    assert breakdown["execution_charge"].total == Decimal("0.0007")


@pytest.mark.parametrize(
    ("model", "usage"),
    [
        ("openrouter/openai/gpt-5.4-nano", None),
        ("openrouter/openai/gpt-5.4-nano", {}),
        ("openrouter/openai/gpt-5.4-nano", {"cost": True}),
        ("xai/grok-4", None),
        ("xai/grok-4", {}),
        ("xai/grok-4", {"cost_in_usd_ticks": True}),
        ("xai/grok-4", {"cost_in_usd_ticks": "42000000"}),
        ("xai/grok-4", {"cost_in_usd_ticks": -1}),
    ],
)
def test_exact_receipt_provider_fails_before_local_rate_calculation(model, usage):
    from framework.llm import litellm_service
    from framework.llm.litellm_service import ProviderCostReceiptMissingError

    with (
        patch("framework.llm.litellm_service.compute_cost") as compute_cost,
        pytest.raises(ProviderCostReceiptMissingError),
    ):
        litellm_service._cost_breakdown_for_exact_model(
            model_name=model,
            requested_model_name=model,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=0,
            cache_write_tokens=0,
            service_tier=None,
            usage=usage,
        )

    compute_cost.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["openrouter/openai/gpt-5.4-nano", "xai/grok-4"])
async def test_raw_exact_receipt_completion_without_receipt_fails_without_recording_usage(model):
    from framework.llm import litellm_service

    response = SimpleNamespace(
        id="generation-raw-missing-receipt",
        model=model,
        usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0),
    )
    with (
        patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock) as record_usage,
        pytest.raises(litellm_service.ProviderCostReceiptMissingError),
    ):
        await litellm_service.record_raw_chat_completion_usage(
            tenant_id="tenant-a",
            context=None,
            model=model,
            response=response,
            duration_ms=12,
            usage_event_key="usage-raw-missing-receipt",
            credential_version_reference="sha256:credential-version-1",
            charge_plan=_receipt_charge_plan(model),
        )

    # The probe path holds no reservation, so nothing bounds the spend and the
    # fail-closed error is still the honest outcome.
    record_usage.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["openrouter/openai/gpt-5.4-nano", "xai/grok-4"])
async def test_streaming_exact_receipt_completion_without_receipt_records_a_reservation_ceiling(model):
    """No receipt is not no charge: bound the completed turn by the capacity it held."""
    from framework.llm import litellm_service
    from framework.llm.litellm_service import (
        _BudgetReservation,
        _BudgetReservationBundle,
        _StreamUsageTokens,
    )

    service = litellm_service.LiteLLMService.__new__(litellm_service.LiteLLMService)
    service.enable_cost_tracking = True
    service.enable_token_counting = True
    service._extract_stream_usage_tokens = AsyncMock(return_value=_StreamUsageTokens(0, 0, 0, 0, 0, 0, False, 0))
    reservations = _BudgetReservationBundle(
        tenant=_BudgetReservation(key="budget:tenant-a", amount=Decimal("0.60"), reservation_id="lease-a")
    )

    with patch("framework.llm.litellm_service._record_llm_usage_event", new_callable=AsyncMock) as record_usage:
        await service._record_stream_usage_accounting(
            response_metadata={
                "_provider_generation_id": "generation-stream-missing-receipt",
                "_provider_credential_reference": "sha256:key-version-1",
            },
            last_chunk_usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0),
            messages=[],
            collected_content=[],
            collected_reasoning=[],
            tool_call_slots={},
            model=model,
            observed_model=model,
            context=None,
            reasoning_effort=None,
            requested_service_tier=None,
            actual_service_tier=None,
            provider_reported_service_tier=None,
            llmobs_operation="responses_api",
            tenant_id="tenant-a",
            completed=True,
            stream_error_type=None,
            stream_start=0.0,
            first_token_time=None,
            usage_event_key="usage-stream-missing-receipt",
            budget_reservations=reservations,
            charge_plan=_receipt_charge_plan(model),
        )

    recorded = record_usage.await_args.kwargs
    charge = recorded["execution_charge"]
    assert charge is not None
    assert charge.source == "estimated_ceiling"
    assert charge.total == Decimal("0.60")
    assert recorded["total_cost_usd"] == Decimal("0.60")
    assert recorded["rate_card_id"] is None


def test_openrouter_cache_write_tokens_are_extracted_from_prompt_details():
    from framework.llm.litellm_service import _extract_cache_tokens

    usage = SimpleNamespace(
        prompt_tokens_details=SimpleNamespace(cached_tokens=11, cache_write_tokens=7),
    )

    assert _extract_cache_tokens(usage) == (11, 7)


@pytest.mark.asyncio
async def test_interrupted_stream_books_a_flagged_ceiling_and_never_a_locally_inferred_price():
    """The tokens are real, so the spend is real; only its exactness is not."""
    from framework.billing.provider_dispatch_attempt import ProviderDispatchAttempt
    from framework.llm import litellm_service
    from framework.llm.litellm_service import _BudgetReservation, _BudgetReservationBundle, _StreamUsageTokens

    service = litellm_service.LiteLLMService.__new__(litellm_service.LiteLLMService)
    service.enable_cost_tracking = True
    service.enable_token_counting = True
    service._extract_stream_usage_tokens = AsyncMock(return_value=_StreamUsageTokens(100, 25, 0, 0, 0, 0, False, 0))
    reservations = _BudgetReservationBundle(
        tenant=_BudgetReservation(key="budget:tenant-a", amount=Decimal("0.90"), reservation_id="lease-a"),
        release_delegated=True,
    )
    dispatch_attempt = ProviderDispatchAttempt(outbox_id="dispatch-1", tenant_id="tenant-a")

    with (
        patch("framework.llm.litellm_service._cost_breakdown_for_exact_model") as price,
        patch("framework.llm.litellm_service._record_llm_usage_event", new=AsyncMock()) as record_usage,
    ):
        await service._record_stream_usage_accounting(
            response_metadata={"_usage": {"provider_usage": {"prompt_tokens": 100, "completion_tokens": 25}}},
            last_chunk_usage=None,
            messages=[],
            collected_content=["partial"],
            collected_reasoning=[],
            tool_call_slots={},
            model="openai/gpt-5.4-mini",
            observed_model="openai/gpt-5.4-mini",
            context=None,
            reasoning_effort=None,
            requested_service_tier=None,
            actual_service_tier=None,
            provider_reported_service_tier=None,
            llmobs_operation="chat_completion",
            tenant_id="tenant-a",
            completed=False,
            stream_error_type="TimeoutError",
            stream_start=0.0,
            first_token_time=None,
            usage_event_key="usage-interrupted",
            budget_reservations=reservations,
            provider_dispatch_attempt=dispatch_attempt,
            charge_plan=_receipt_charge_plan("openai/gpt-5.4-mini"),
        )

    # No local token-count pricing was passed off as the provider's price.
    price.assert_not_called()
    recorded = record_usage.await_args.kwargs
    assert recorded["success"] is False
    charge = recorded["execution_charge"]
    assert charge is not None
    assert charge.source == "estimated_ceiling"
    assert charge.total == Decimal("0.90")
    assert recorded["total_cost_usd"] == Decimal("0.90")
    assert recorded["input_cost_usd"] == 0
    assert recorded["output_cost_usd"] == 0
    assert recorded["rate_card_id"] is None
    # The charge is durable, so the hold and the dispatch row are settled too.
    assert recorded["budget_reservations"] is reservations
    assert recorded["provider_dispatch_attempt"] is dispatch_attempt
    assert recorded["installation_id"] == "installation-test"
    assert recorded["billing_scope_id"] == "billing-scope-test"
    assert recorded["credential_version_id"] == "credential-version-test"


def test_auto_service_tier_requires_provider_report_for_exact_rate_card_accounting():
    from framework.llm import litellm_service
    from framework.llm.litellm_service import ProviderServiceTierMissingError, _local_development_rate_card

    effective_at = datetime(2026, 8, 22, tzinfo=timezone.utc)
    plan = litellm_service.ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        provider="openai",
        operation="chat_completion",
        effective_at=effective_at,
        request_dimensions={"service_tier": "auto"},
        rate_card=_local_development_rate_card(
            model="openai/gpt-5.4",
            provider="openai",
            operation="chat_completion",
            effective_at=effective_at,
        ),
    )

    with pytest.raises(ProviderServiceTierMissingError, match="openai/gpt-5.4"):
        litellm_service._service_tier_for_exact_accounting(
            model="openai/gpt-5.4",
            charge_plan=plan,
            requested_service_tier="auto",
            provider_reported_service_tier=None,
        )

    assert (
        litellm_service._service_tier_for_exact_accounting(
            model="openai/gpt-5.4",
            charge_plan=plan,
            requested_service_tier="auto",
            provider_reported_service_tier="priority",
        )
        == "priority"
    )
