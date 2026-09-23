from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.mark.parametrize("authorization", ["scope_bound", "standard_list", "unconfigured", None])
@pytest.mark.parametrize(
    "operation,model",
    [
        ("chat_completion", "openai/gpt-5.4"),
        ("embedding", "openai/text-embedding-3-small"),
    ],
)
async def test_capture_code_prices_without_pricing_database(monkeypatch, authorization, operation, model):
    from framework.billing import provider_rate_cards
    from framework.llm import litellm_service as service

    monkeypatch.setattr(service.config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "")
    monkeypatch.setattr(service.config_settings, "AGENTFLOW_INSTALLATION_ID", "installation-test")
    monkeypatch.setattr(service.config_settings, "local_development_features_enabled", lambda: False)
    store = AsyncMock(side_effect=AssertionError("Pricing attempted database I/O"))
    monkeypatch.setattr(provider_rate_cards, "control_database_engine", store)
    credentials = SimpleNamespace(
        billing_scope_id="scope",
        credential_version_id="version",
        billing_scope_kind="byo",
        pricing_authorization=authorization,
    )
    plan = await service.capture_provider_charge_plan(
        model=model, operation=operation, credentials=credentials, effective_at=datetime.now(timezone.utc)
    )
    assert plan.rate_card.source == "code_model_catalog"
    assert plan.billing_scope_id == "scope"
    assert credentials.pricing_authorization == authorization
    store.assert_not_called()


def test_old_capture_remains_exact_after_catalog_changes(monkeypatch):
    from dataclasses import replace

    from framework.billing import code_pricing
    from framework.billing.code_pricing import code_catalog_rate_card
    from framework.billing.provider_rate_cards import price_provider_rate_card

    old = code_catalog_rate_card(model="openai/gpt-5.4", provider="openai", operation="chat_completion")
    original = code_pricing.get_code_model_spec("openai/gpt-5.4")
    changed = replace(original, cost_per_1k_tokens={**original.cost_per_1k_tokens, "input": Decimal("9")})
    monkeypatch.setattr(code_pricing, "get_code_model_spec", lambda _model: changed)
    new = code_catalog_rate_card(model="openai/gpt-5.4", provider="openai", operation="chat_completion")

    def settle(card):
        return price_provider_rate_card(
            rate_card=card,
            model="openai/gpt-5.4",
            operation="chat_completion",
            request_dimensions={"service_tier": "default", "long_context_tier": "standard"},
            meter_quantities={"input_tokens": Decimal(1000)},
        ).total_cost_usd

    assert settle(old) == original.cost_per_1k_tokens["input"]
    assert settle(new) == Decimal("9")
    assert old.digest != new.digest
    assert old.rate_card_id != new.rate_card_id
    assert old.source_version != new.source_version


@pytest.mark.parametrize("count", [1, 500])
async def test_listing_pricing_has_zero_database_or_credential_io(monkeypatch, count):
    from framework.billing import provider_rate_cards
    from framework.services.tenant_llm_service import TenantLLMService

    service = TenantLLMService()
    blocked = AsyncMock(side_effect=AssertionError("Pricing must be in memory"))
    monkeypatch.setattr(service, "resolve_litellm_credentials", blocked)
    monkeypatch.setattr(provider_rate_cards, "control_database_engine", blocked)
    result = await service.resolve_model_pricing_details("tenant", ["openai/gpt-5.4"] * count, credential_mode="byo")
    assert result["openai/gpt-5.4"].priceable
    blocked.assert_not_called()


async def test_catalog_startup_never_loads_or_refreshes_persisted_prices(monkeypatch):
    from app import lifespan
    from framework.llm import model_catalog

    blocked = AsyncMock(side_effect=AssertionError("Catalog startup performed pricing I/O"))
    monkeypatch.setattr(model_catalog, "get_model_catalog_service", blocked)
    await lifespan._initialize_model_catalog_readiness()
    blocked.assert_not_called()


@pytest.mark.parametrize(
    "model,operation",
    [
        ("cohere/rerank-v3.5", "rerank"),
        ("bedrock/amazon.titan-embed-text-v2:0", "embedding"),
        ("openai/unknown-model", "chat_completion"),
    ],
)
def test_missing_reviewed_prices_fail_closed(model, operation):
    from framework.billing.code_pricing import code_catalog_rate_card
    from framework.billing.provider_rate_cards import ProviderRateCardMissingEntryError

    with pytest.raises(ProviderRateCardMissingEntryError):
        code_catalog_rate_card(model=model, provider=model.split("/")[0], operation=operation)


@pytest.mark.parametrize(
    "operation,model,meter,quantity,expected",
    [
        ("embedding", "openai/text-embedding-3-small", "input_tokens", 1000, "0.00002"),
        ("tts", "xai/tts", "input_characters", 1000000, "15"),
    ],
)
def test_operation_schedule_settles_exact_units(operation, model, meter, quantity, expected):
    from framework.billing.code_pricing import code_catalog_rate_card
    from framework.billing.provider_rate_cards import price_provider_rate_card

    card = code_catalog_rate_card(model=model, provider=model.split("/")[0], operation=operation)
    charge = price_provider_rate_card(
        rate_card=card,
        model=model,
        operation=operation,
        request_dimensions={},
        meter_quantities={meter: Decimal(quantity)},
    )
    assert charge.total_cost_usd == Decimal(expected)


@pytest.mark.parametrize(
    "field,value", [("unit_price", -1), ("unit_price", "NaN"), ("unit_size", "0"), ("meter", "guessed_units")]
)
def test_operation_catalog_rejects_invalid_financial_metadata(tmp_path, field, value):
    import json
    from pathlib import Path

    from framework.llm.operation_catalog import load_operation_prices

    payload = json.loads(Path("framework/llm/catalog/operations.json").read_text())
    payload["models"]["xai/tts"][field] = value
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        load_operation_prices(path)


@pytest.mark.parametrize("legacy", ["scope_bound", "unconfigured", "standard_list", None])
def test_legacy_configuration_is_standard_for_future_execution(legacy):
    from framework.services.tenant_llm_service import TenantLLMService

    config = SimpleNamespace(pricing_authorization=legacy)
    assert TenantLLMService.pricing_authorization_for_configuration(config) == "standard_list"
    assert config.pricing_authorization == legacy


def test_configuration_api_cannot_select_custom_prices():
    from pydantic import ValidationError

    from app.endpoints.llm import SaveLLMConfigRequest

    with pytest.raises(ValidationError):
        SaveLLMConfigRequest(provider="openai", pricing_authorization="scope_bound")
    assert SaveLLMConfigRequest(provider="openai", pricing_authorization="standard_list")


@pytest.mark.parametrize("stored_provider", ["openai", "anthropic"])
async def test_legacy_scope_marker_does_not_reclassify_or_break_identity(monkeypatch, stored_provider):
    from contextlib import asynccontextmanager
    from unittest.mock import MagicMock

    from framework.billing import provider_rate_cards as store

    connection = MagicMock()
    inserted = MagicMock()
    inserted.scalar_one_or_none.return_value = None
    stored = MagicMock()
    stored.mappings.return_value.one.return_value = {
        "installation_id": "installation",
        "provider": stored_provider,
        "scope_kind": "platform",
    }
    connection.execute = AsyncMock(side_effect=[inserted, stored])

    @asynccontextmanager
    async def begin():
        yield connection

    monkeypatch.setattr(store, "_require_store", lambda: "installation")
    monkeypatch.setattr(store, "ensure_control_database_identity", AsyncMock())
    monkeypatch.setattr(store, "control_database_engine", lambda: SimpleNamespace(begin=begin))
    scope = store.ProviderBillingScope(
        billing_scope_id="old-scope", provider="openai", scope_kind="platform", pricing_authorization="standard_list"
    )
    if stored_provider == "openai":
        await store.register_provider_billing_scope(scope)
    else:
        with pytest.raises(store.ProviderRateCardConflictError):
            await store.register_provider_billing_scope(scope)
    statements = [str(call.args[0]) for call in connection.execute.await_args_list]
    assert "ON CONFLICT" in statements[0] and "DO NOTHING" in statements[0]
    assert "pricing_authorization" not in statements[1]
    assert all("UPDATE" not in statement for statement in statements)


@pytest.mark.parametrize("model", ["openrouter/openai/gpt-5.4", "xai/grok-4"])
async def test_receipt_authority_is_not_replaced_by_catalog_rates(monkeypatch, model):
    from framework.llm import litellm_service as service

    monkeypatch.setattr(service.config_settings, "AGENTFLOW_INSTALLATION_ID", "installation")
    monkeypatch.setattr(service, "_code_catalog_rate_card", lambda **_kwargs: pytest.fail("Receipt replaced by rates"))
    plan = await service.capture_provider_charge_plan(
        model=model,
        operation="chat_completion",
        credentials=SimpleNamespace(billing_scope_id="scope", credential_version_id="version"),
        effective_at=datetime.now(timezone.utc),
    )
    assert plan.rate_card is None
