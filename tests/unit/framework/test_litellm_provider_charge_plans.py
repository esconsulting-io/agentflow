import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest


def _resolved_credentials(*, pricing_authorization="scope_bound"):
    return SimpleNamespace(
        params={},
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        billing_scope_kind="platform",
        pricing_authorization=pricing_authorization,
    )


@pytest.fixture(autouse=True)
def isolate_provider_dispatch_intent(monkeypatch):
    from framework.llm.litellm_service import _BudgetReservationBundle

    # Existing tests below exercise explicitly configured scope-bound pricing.
    monkeypatch.setenv("AGENTFLOW_PLATFORM_STANDARD_LIST_PRICING_PROVIDERS", "")
    with (
        patch(
            "framework.llm.litellm_service.arm_provider_dispatch_accounting",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_resolved_credentials()),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
    ):
        yield


@pytest.mark.parametrize(
    "model",
    [
        "openai/gpt-5.4",
        "openai/gpt-5.4-mini",
        "gemini/gemini-2.5-flash",
        "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
    ],
)
async def test_standard_list_chat_captures_code_prices_without_rate_card_store(monkeypatch, model):
    from framework.billing.attempt_price_snapshot import snapshot_provider_rate_card
    from framework.billing.provider_rate_cards import price_provider_rate_card
    from framework.llm import litellm_service
    from framework.llm.model_registry import get_code_catalog_digest, get_code_model_spec

    monkeypatch.setattr(litellm_service.config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql://unused")
    monkeypatch.setattr(litellm_service, "_agentflow_execution_installation_id", lambda: "installation-test")
    store = AsyncMock(side_effect=AssertionError("Standard-list chat must not read persisted rate cards"))
    monkeypatch.setattr(litellm_service, "get_effective_rate_card", store)
    plan = await litellm_service.capture_provider_charge_plan(
        model=model,
        operation="chat_completion",
        credentials=_resolved_credentials(pricing_authorization="standard_list"),
        effective_at=datetime.now(timezone.utc),
    )
    assert plan.rate_card is not None
    assert plan.rate_card.source == "code_model_catalog"
    assert plan.rate_card.source_version == get_code_catalog_digest()
    snapshot = snapshot_provider_rate_card(
        rate_card=plan.rate_card,
        model_name=model,
        operation="chat_completion",
        request_dimensions=plan.request_dimensions,
        ceiling_usd=Decimal("1"),
        conservative=False,
    )
    assert snapshot.source_version == get_code_catalog_digest()
    assert snapshot.model_name == model
    input_price = get_code_model_spec(model).cost_per_1k_tokens["input"]
    assert any(rate.meter == "input_tokens" and rate.unit_price == input_price for rate in snapshot.rates)
    # Settlement must not consult today's catalog after capture.
    monkeypatch.setattr(litellm_service, "get_code_model_spec", lambda _model: pytest.fail("Repriced after capture"))
    from framework.billing.bedrock_billing_dimensions import bedrock_pricing_model_id

    charge = price_provider_rate_card(
        rate_card=plan.rate_card,
        model=bedrock_pricing_model_id(model) if model.startswith("bedrock/") else model,
        operation="chat_completion",
        request_dimensions={**plan.request_dimensions, "long_context_tier": "standard"},
        meter_quantities={"input_tokens": Decimal("1000")},
    )
    assert charge.total_cost_usd == input_price
    store.assert_not_awaited()


@pytest.mark.parametrize("scope_kind,explicit_policy", [("platform", False), ("platform", True), ("byo", False)])
async def test_implicit_platform_pricing_uses_catalog_without_rewriting_billing_identity(
    monkeypatch, scope_kind, explicit_policy
):
    from framework.llm import litellm_service

    monkeypatch.setattr(litellm_service.config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql://unused")
    monkeypatch.setattr(litellm_service, "_agentflow_execution_installation_id", lambda: "installation-test")
    if not explicit_policy:
        monkeypatch.delenv("AGENTFLOW_PLATFORM_STANDARD_LIST_PRICING_PROVIDERS", raising=False)
    credentials = _resolved_credentials(pricing_authorization="scope_bound")
    credentials.billing_scope_kind = scope_kind
    store = AsyncMock(return_value=None)
    monkeypatch.setattr(litellm_service, "get_effective_rate_card", store)

    async def capture():
        return await litellm_service.capture_provider_charge_plan(
            model="openai/gpt-5.4",
            operation="chat_completion",
            credentials=credentials,
            effective_at=datetime.now(timezone.utc),
        )

    if scope_kind == "platform" and not explicit_policy:
        plan = await capture()
        assert plan.rate_card is not None
        assert plan.rate_card.source == "code_model_catalog"
        assert plan.billing_scope_id == credentials.billing_scope_id
        assert plan.credential_version_id == credentials.credential_version_id
        assert credentials.pricing_authorization == "scope_bound"
        store.assert_not_awaited()
    else:
        with pytest.raises(litellm_service.ModelPricingMissingError):
            await capture()
        store.assert_awaited_once()


@pytest.mark.parametrize("model", ["openai/gpt-5.4", "openrouter/openai/gpt-5.4-nano"])
async def test_charge_plan_capture_requires_control_database_before_any_paid_dispatch(monkeypatch, model):
    from framework.llm import litellm_service

    monkeypatch.setattr(litellm_service.config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "")
    monkeypatch.setattr(litellm_service.config_settings, "local_development_features_enabled", lambda: False)
    get_rate_card = AsyncMock()
    monkeypatch.setattr(litellm_service, "get_effective_rate_card", get_rate_card)

    with pytest.raises(litellm_service.LLMUsageAccountingError, match="CONTROL_DATABASE_URL"):
        await litellm_service.capture_provider_charge_plan(
            model=model,
            operation="chat_completion",
            credentials=_resolved_credentials(),
            effective_at=datetime.now(timezone.utc),
        )

    get_rate_card.assert_not_awaited()


async def test_local_development_charge_plan_snapshots_direct_provider_pricing(monkeypatch):
    from framework.llm import litellm_service

    monkeypatch.setattr(litellm_service.config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "")
    monkeypatch.setattr(litellm_service.config_settings, "AGENTFLOW_INSTALLATION_ID", "")
    monkeypatch.setattr(litellm_service.config_settings, "local_development_features_enabled", lambda: True)

    charge_plan = await litellm_service.capture_provider_charge_plan(
        model="openai/gpt-5.4",
        operation="chat_completion",
        credentials=SimpleNamespace(
            params={},
            billing_scope_id=None,
            credential_version_id=None,
        ),
        effective_at=datetime.now(timezone.utc),
    )

    assert charge_plan.installation_id == "local-development"
    assert charge_plan.billing_scope_id == "local-development"
    assert charge_plan.credential_version_id == "local-development"
    assert charge_plan.rate_card is not None
    assert charge_plan.rate_card.source == "local-development-compatibility"


async def test_gemini_charge_plan_uses_google_billing_provider(monkeypatch):
    from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
    from framework.llm import litellm_service

    card = ProviderRateCard(
        rate_card_id="provider-rate-card:test:google",
        billing_scope_id=None,
        provider="google",
        source="google_pricing",
        source_version="2026-08-22",
        currency="USD",
        effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
        entries=tuple(
            ProviderRateEntry(
                model="gemini/gemini-2.5-flash",
                operation="chat_completion",
                meter=meter,
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("0.30"),
            )
            for meter in (
                "input_tokens",
                "output_tokens",
                "cached_input_tokens",
                "cache_write_input_tokens",
            )
        ),
    )
    get_rate_card = AsyncMock(return_value=card)
    monkeypatch.setattr(
        litellm_service.config_settings,
        "AGENTFLOW_CONTROL_DATABASE_URL",
        "postgresql+asyncpg://control/agentflow",
    )
    monkeypatch.setattr(litellm_service, "get_effective_rate_card", get_rate_card)
    monkeypatch.setattr(litellm_service, "_agentflow_execution_installation_id", lambda: "installation-test")

    plan = await litellm_service.capture_provider_charge_plan(
        model="gemini/gemini-2.5-flash",
        operation="chat_completion",
        credentials=_resolved_credentials(),
        effective_at=datetime.now(timezone.utc),
    )

    assert plan.provider == "google"
    get_rate_card.assert_awaited_once_with(
        provider="google",
        billing_scope_id="billing-scope-test",
        effective_at=plan.effective_at,
    )


async def test_direct_provider_charge_plan_rejects_incomplete_card_before_dispatch(monkeypatch):
    from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
    from framework.llm import litellm_service

    card = ProviderRateCard(
        rate_card_id="provider-rate-card:test:openai:incomplete",
        billing_scope_id=None,
        provider="openai",
        source="openai_pricing",
        source_version="2026-08-22",
        currency="USD",
        effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
        entries=(
            ProviderRateEntry(
                model="openai/gpt-5.4-mini",
                operation="chat_completion",
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("0.30"),
                dimensions={"service_tier": "default"},
            ),
        ),
    )
    monkeypatch.setattr(
        litellm_service.config_settings,
        "AGENTFLOW_CONTROL_DATABASE_URL",
        "postgresql+asyncpg://control/agentflow",
    )
    monkeypatch.setattr(litellm_service, "get_effective_rate_card", AsyncMock(return_value=card))

    with pytest.raises(litellm_service.ModelPricingMissingError):
        await litellm_service.capture_provider_charge_plan(
            model="openai/gpt-5.4-mini",
            operation="chat_completion",
            credentials=_resolved_credentials(),
            effective_at=datetime.now(timezone.utc),
            request_dimensions={"service_tier": "default"},
        )


def _openai_charge_plan(*, cache_meters: tuple[str, ...]):
    from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
    from framework.llm.litellm_service import ProviderChargePlan

    model = "openai/gpt-5.4-mini"
    effective_at = datetime(2026, 8, 22, tzinfo=timezone.utc)
    prices = {
        "input_tokens": Decimal("0.30"),
        "output_tokens": Decimal("1.20"),
        "cached_input_tokens": Decimal("0.03"),
        "cache_write_input_tokens": Decimal("0.375"),
    }
    card = ProviderRateCard(
        rate_card_id="provider-rate-card:test:openai:cache-optional",
        billing_scope_id="billing-scope-test",
        provider="openai",
        source="openai_pricing",
        source_version="2026-08-22",
        currency="USD",
        effective_from=effective_at,
        entries=tuple(
            ProviderRateEntry(
                model=model,
                operation="chat_completion",
                meter=meter,
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=prices[meter],
            )
            for meter in ("input_tokens", "output_tokens", *cache_meters)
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


def test_missing_unused_cache_meters_keep_exact_rate_card_provenance() -> None:
    from framework.llm.litellm_service import _cost_breakdown_for_exact_model

    breakdown, used_requested_model_fallback = _cost_breakdown_for_exact_model(
        model_name="openai/gpt-5.4-mini",
        requested_model_name="openai/gpt-5.4-mini",
        input_tokens=100,
        output_tokens=50,
        cached_tokens=0,
        cache_write_tokens=0,
        service_tier=None,
        charge_plan=_openai_charge_plan(cache_meters=()),
    )

    assert used_requested_model_fallback is False
    assert breakdown is not None
    charge = breakdown["execution_charge"]
    assert charge.source == "rate_card"
    assert {line.meter for line in charge.lines} == {"input_tokens", "output_tokens"}


@pytest.mark.parametrize(
    ("cached_tokens", "cache_write_tokens", "expected_meter"),
    [
        (100, 0, "cached_input_tokens"),
        (0, 100, "cache_write_input_tokens"),
    ],
)
def test_missing_used_cache_meter_keeps_estimated_ceiling_provenance(
    cached_tokens: int,
    cache_write_tokens: int,
    expected_meter: str,
) -> None:
    from framework.llm.litellm_service import _cost_breakdown_for_exact_model

    breakdown, used_requested_model_fallback = _cost_breakdown_for_exact_model(
        model_name="openai/gpt-5.4-mini",
        requested_model_name="openai/gpt-5.4-mini",
        input_tokens=100,
        output_tokens=50,
        cached_tokens=cached_tokens,
        cache_write_tokens=cache_write_tokens,
        service_tier=None,
        charge_plan=_openai_charge_plan(cache_meters=()),
    )

    assert used_requested_model_fallback is False
    assert breakdown is not None
    charge = breakdown["execution_charge"]
    assert charge.source == "estimated_ceiling"
    assert charge.source_reference == "provider-rate-card:test:openai:cache-optional"
    assert next(line for line in charge.lines if line.meter == expected_meter).amount > 0


def test_published_cache_meters_keep_exact_rate_card_provenance() -> None:
    from framework.llm.litellm_service import _cost_breakdown_for_exact_model

    breakdown, used_requested_model_fallback = _cost_breakdown_for_exact_model(
        model_name="openai/gpt-5.4-mini",
        requested_model_name="openai/gpt-5.4-mini",
        input_tokens=100,
        output_tokens=50,
        cached_tokens=25,
        cache_write_tokens=10,
        service_tier=None,
        charge_plan=_openai_charge_plan(
            cache_meters=("cached_input_tokens", "cache_write_input_tokens"),
        ),
    )

    assert used_requested_model_fallback is False
    assert breakdown is not None
    assert breakdown["execution_charge"].source == "rate_card"


async def test_chat_rejects_unresolved_rate_dimension_before_provider_dispatch(monkeypatch):
    from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
    from framework.llm import litellm_service
    from framework.llm.litellm_service import LiteLLMService

    model = "openai/gpt-5.4-mini"
    entries = tuple(
        ProviderRateEntry(
            model=model,
            operation="chat_completion",
            meter=meter,
            unit="token",
            unit_size=Decimal("1000000"),
            unit_price=Decimal("0.30"),
            dimensions={"billing_variant": billing_variant},
        )
        for meter in (
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "cache_write_input_tokens",
        )
        for billing_variant in ("standard", "premium")
    )
    card = ProviderRateCard(
        rate_card_id="provider-rate-card:test:openai:ambiguous-dimension",
        billing_scope_id=None,
        provider="openai",
        source="openai_pricing",
        source_version="2026-08-22",
        currency="USD",
        effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
        entries=entries,
    )
    monkeypatch.setattr(
        litellm_service.config_settings,
        "AGENTFLOW_CONTROL_DATABASE_URL",
        "postgresql+asyncpg://control/agentflow",
    )
    monkeypatch.setattr(litellm_service.config_settings, "AGENTFLOW_INSTALLATION_ID", "installation-test")
    monkeypatch.setattr(litellm_service, "get_effective_rate_card", AsyncMock(return_value=card))
    service = LiteLLMService.__new__(LiteLLMService)
    service.default_model = model
    service.request_timeout = 60
    service.enable_token_counting = True
    service.enable_cost_tracking = True
    service.enable_overhead_monitoring = False
    service._tenant_llm_service = None
    service._llm_semaphore = asyncio.BoundedSemaphore(1)

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model=model)),
        ),
        patch("framework.llm.litellm_service.record_llm_request_snapshot", new=AsyncMock()),
        patch("framework.llm.litellm_service._record_failed_provider_attempt", new=AsyncMock()),
        patch("framework.llm.litellm_service.litellm") as provider,
        pytest.raises(litellm_service.ModelPricingMissingError),
    ):
        provider.get_supported_openai_params.return_value = ["temperature", "stream"]
        provider.acompletion = AsyncMock(side_effect=AssertionError("provider dispatch must not run"))
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model=model,
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
        )

    provider.acompletion.assert_not_awaited()


def test_provider_request_rate_dimensions_include_reasoning_effort():
    from framework.llm.litellm_service import _provider_request_rate_dimensions

    assert _provider_request_rate_dimensions(
        model="openai/gpt-5.4-mini",
        params={"reasoning_effort": "high"},
        service_tier="default",
    ) == {
        "reasoning_effort": "high",
        "service_tier": "default",
    }


def test_provider_request_rate_dimensions_make_omitted_tier_default_explicit():
    from framework.llm.litellm_service import _provider_request_rate_dimensions

    assert _provider_request_rate_dimensions(
        model="anthropic/claude-opus-4-6",
        params={"reasoning_effort": "low"},
        service_tier=None,
    ) == {
        "reasoning_effort": "low",
        "service_tier": "default",
    }


def test_bedrock_request_dimensions_defer_long_context_tier_until_usage_is_known():
    from framework.llm.litellm_service import _provider_request_rate_dimensions

    dimensions = _provider_request_rate_dimensions(
        model="bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
        params={"aws_region_name": "us-east-1", "reasoning_effort": "high"},
        service_tier="default",
    )

    assert dimensions == {
        "reasoning_effort": "high",
        "routing_type": "in_region",
        "service_tier": "default",
        "source_region": "us-east-1",
    }


async def test_bedrock_profile_charge_plan_uses_dispatch_model_capabilities(monkeypatch):
    from framework.billing.bedrock_price_list import AWS_BEDROCK_RATE_CARD_SOURCE
    from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
    from framework.llm import litellm_service

    dispatch_model = "bedrock/us.anthropic.claude-sonnet-4-6"
    pricing_model = "bedrock/anthropic.claude-sonnet-4-6"
    dimensions = {
        "routing_type": "geo",
        "service_tier": "default",
        "source_region": "us-west-2",
    }
    rate_dimensions = {**dimensions, "long_context_tier": "standard"}
    card = ProviderRateCard(
        rate_card_id="provider-rate-card:test:bedrock:profile",
        billing_scope_id="billing-scope-test",
        provider="bedrock",
        source=AWS_BEDROCK_RATE_CARD_SOURCE,
        source_version=(
            "AmazonBedrockFoundationModels@2026-08-22T00:00:00Z;"
            "pricing-page-extended-access@2025-12-01;sha256:0123456789abcdef01234567"
        ),
        currency="USD",
        effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
        entries=tuple(
            ProviderRateEntry(
                model=pricing_model,
                operation="chat_completion",
                meter=meter,
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=price,
                dimensions=rate_dimensions,
            )
            for meter, price in (
                ("input_tokens", Decimal("3.30")),
                ("output_tokens", Decimal("16.50")),
                ("cached_input_tokens", Decimal("0.33")),
            )
        ),
    )
    get_rate_card = AsyncMock(return_value=card)
    monkeypatch.setattr(
        litellm_service.config_settings,
        "AGENTFLOW_CONTROL_DATABASE_URL",
        "postgresql+asyncpg://control/agentflow",
    )
    monkeypatch.setattr(litellm_service, "get_effective_rate_card", get_rate_card)
    monkeypatch.setattr(litellm_service, "_agentflow_execution_installation_id", lambda: "installation-test")

    original_get_model_spec = litellm_service.get_model_spec

    def get_dispatch_model_spec(model):
        if model == dispatch_model:
            return SimpleNamespace(supported_prompt_cache_ttls=frozenset())
        if model == pricing_model:
            return None
        return original_get_model_spec(model)

    monkeypatch.setattr(litellm_service, "get_model_spec", get_dispatch_model_spec)

    plan = await litellm_service.capture_provider_charge_plan(
        model=dispatch_model,
        operation="chat_completion",
        credentials=_resolved_credentials(),
        effective_at=datetime.now(timezone.utc),
        request_dimensions=dimensions,
    )

    assert plan.provider == "bedrock"
    assert plan.rate_card is card


def test_preflight_rejects_dynamic_tier_missing_from_any_mandatory_meter():
    from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
    from framework.llm.litellm_service import ModelPricingMissingError, _preflight_provider_rate_card

    model = "openai/gpt-5.4-mini"
    effective_at = datetime(2026, 8, 23, tzinfo=timezone.utc)
    standard_entries = tuple(
        ProviderRateEntry(
            model=model,
            operation="chat_completion",
            meter=meter,
            unit="token",
            unit_size=Decimal("1000000"),
            unit_price=Decimal("0.30"),
            dimensions={"long_context_tier": "standard"},
        )
        for meter in (
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "cache_write_input_tokens",
        )
    )
    incomplete_long_context_entries = tuple(
        ProviderRateEntry(
            model=model,
            operation="chat_completion",
            meter=meter,
            unit="token",
            unit_size=Decimal("1000000"),
            unit_price=Decimal("0.60"),
            dimensions={"long_context_tier": "above_200000_tokens"},
        )
        for meter in ("output_tokens", "cached_input_tokens", "cache_write_input_tokens")
    )
    card = ProviderRateCard(
        rate_card_id="provider-rate-card:test:openai:incomplete-long-context",
        billing_scope_id=None,
        provider="openai",
        source="openai_pricing",
        source_version="2026-08-23",
        currency="USD",
        effective_from=effective_at,
        entries=standard_entries + incomplete_long_context_entries,
    )

    with pytest.raises(ModelPricingMissingError):
        _preflight_provider_rate_card(
            rate_card=card,
            model=model,
            operation="chat_completion",
            request_dimensions={},
        )


async def test_long_aged_catalog_snapshot_does_not_block_dispatch(monkeypatch):
    """A sealed standard-list card authorizes dispatch however old the catalog snapshot is."""
    from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
    from framework.llm import litellm_service

    card = ProviderRateCard(
        rate_card_id="provider-rate-card:test:google:aged-snapshot",
        billing_scope_id=None,
        provider="google",
        source="google_pricing",
        source_version="reviewed@2026-08-22",
        currency="USD",
        effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
        entries=tuple(
            ProviderRateEntry(
                model="gemini/gemini-2.5-flash",
                operation="chat_completion",
                meter=meter,
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("0.30"),
            )
            for meter in (
                "input_tokens",
                "output_tokens",
                "cached_input_tokens",
                "cache_write_input_tokens",
            )
        ),
    )
    get_rate_card = AsyncMock(return_value=card)
    monkeypatch.setattr(
        litellm_service.config_settings,
        "AGENTFLOW_CONTROL_DATABASE_URL",
        "postgresql+asyncpg://control/agentflow",
    )
    monkeypatch.setattr(litellm_service, "get_effective_rate_card", get_rate_card)
    monkeypatch.setattr(litellm_service, "_agentflow_execution_installation_id", lambda: "installation-test")

    plan = await litellm_service.capture_provider_charge_plan(
        model="gemini/gemini-2.5-flash",
        operation="chat_completion",
        credentials=_resolved_credentials(),
        effective_at=datetime.now(timezone.utc),
    )

    assert plan.rate_card_id == card.rate_card_id
    get_rate_card.assert_awaited_once()


async def test_bedrock_charge_plan_rejects_legacy_global_card_before_dispatch(monkeypatch):
    from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
    from framework.llm import litellm_service

    model = "bedrock/anthropic.claude-sonnet-4-20250514-v1:0"
    stale_card = ProviderRateCard(
        rate_card_id="provider-rate-card:legacy:bedrock",
        billing_scope_id=None,
        provider="bedrock",
        source="model_catalog",
        source_version="catalog:legacy-global-bedrock-rates",
        currency="USD",
        effective_from=datetime.now(timezone.utc),
        entries=(
            ProviderRateEntry(
                model=model,
                operation="chat_completion",
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000"),
                unit_price=Decimal("0.003"),
                dimensions={},
            ),
        ),
    )
    monkeypatch.setattr(
        litellm_service.config_settings,
        "AGENTFLOW_CONTROL_DATABASE_URL",
        "postgresql+asyncpg://control/agentflow",
    )
    monkeypatch.setattr(litellm_service, "get_effective_rate_card", AsyncMock(return_value=stale_card))

    with pytest.raises(litellm_service.ModelPricingMissingError):
        await litellm_service.capture_provider_charge_plan(
            model=model,
            operation="chat_completion",
            credentials=_resolved_credentials(),
            effective_at=datetime.now(timezone.utc),
            request_dimensions={
                "long_context_tier": "standard",
                "routing_type": "in_region",
                "service_tier": "default",
                "source_region": "us-east-1",
            },
        )


@pytest.mark.parametrize(
    ("enable_cost_tracking", "tenant_id", "message"),
    [
        (False, "tenant-a", "cannot be disabled"),
        (True, None, "requires a tenant_id"),
    ],
)
async def test_production_chat_rejects_accounting_bypass_before_provider_dispatch(
    monkeypatch,
    enable_cost_tracking,
    tenant_id,
    message,
):
    from framework.llm import litellm_service
    from framework.llm.litellm_service import LiteLLMService

    monkeypatch.setattr(
        litellm_service.config_settings,
        "AGENTFLOW_CONTROL_DATABASE_URL",
        "postgresql+asyncpg://control/agentflow",
    )
    monkeypatch.setattr(litellm_service, "get_tenant_id", lambda: None)
    service = LiteLLMService.__new__(LiteLLMService)
    service.default_model = "openai/gpt-5.4"
    service.request_timeout = 60
    service.enable_cost_tracking = enable_cost_tracking
    resolve_model = AsyncMock()

    with (
        patch("framework.llm.litellm_service.resolve_tenant_model", new=resolve_model),
        patch("framework.llm.litellm_service.litellm.acompletion", new=AsyncMock()) as provider_call,
        pytest.raises(litellm_service.LLMUsageAccountingError, match=message),
    ):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
            tenant_id=tenant_id,
        )

    resolve_model.assert_not_awaited()
    provider_call.assert_not_awaited()


async def test_production_responses_rejects_tenantless_dispatch_before_provider(monkeypatch):
    from framework.llm import litellm_service
    from framework.llm.litellm_service import LiteLLMService

    monkeypatch.setattr(
        litellm_service.config_settings,
        "AGENTFLOW_CONTROL_DATABASE_URL",
        "postgresql+asyncpg://control/agentflow",
    )
    monkeypatch.setattr(litellm_service, "get_tenant_id", lambda: None)
    service = LiteLLMService.__new__(LiteLLMService)
    service.default_model = "openai/gpt-5.4"
    service.request_timeout = 60
    service.enable_cost_tracking = True
    resolve_model = AsyncMock()

    with (
        patch("framework.llm.litellm_service.resolve_tenant_model", new=resolve_model),
        patch("framework.llm.litellm_service._litellm_any.aresponses", new=AsyncMock()) as provider_call,
        pytest.raises(litellm_service.LLMUsageAccountingError, match="requires a tenant_id"),
    ):
        await service.create_response(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
            tenant_id=None,
        )

    resolve_model.assert_not_awaited()
    provider_call.assert_not_awaited()


async def test_raw_chat_usage_fails_when_usage_enqueue_does_not_commit():
    from framework.llm import litellm_service

    response = SimpleNamespace(
        model="openai/gpt-5.4",
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )
    record_usage = AsyncMock(return_value=False)
    charge_plan = await litellm_service.capture_provider_charge_plan(
        model="openai/gpt-5.4",
        operation="chat_completion",
        credentials=SimpleNamespace(
            billing_scope_id="billing-scope-test",
            credential_version_id="credential-version-test",
        ),
        effective_at=datetime.now(timezone.utc),
    )

    with (
        patch("framework.llm.litellm_service.record_llm_usage_event", new=record_usage),
        pytest.raises(litellm_service.LLMUsageAccountingError, match="could not be durably recorded"),
    ):
        await litellm_service.record_raw_chat_completion_usage(
            tenant_id="tenant-a",
            context=SimpleNamespace(user_id="user-1"),
            model="openai/gpt-5.4",
            response=response,
            duration_ms=12,
            charge_plan=charge_plan,
        )

    record_usage.assert_awaited_once()
