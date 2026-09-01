from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.endpoints import meta
from framework.llm.helper_models import default_agentflow_helper_models
from framework.llm.model_registry import (
    ModelSpec,
    set_catalog_model_specs,
    set_model_catalog_ready,
)
from framework.llm.provider_model_access import ProviderModelAccess
from framework.services.tenant_llm_service import ResolvedModelPricing, TenantModelPolicy

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.mock_only, pytest.mark.asyncio]


async def _allow_provider_access(*, model_ids: list[str], **_kwargs) -> dict[str, ProviderModelAccess]:
    return {model_id: ProviderModelAccess(accessible=True) for model_id in model_ids}


async def test_agent_model_selector_filters_models_without_tool_support(monkeypatch) -> None:
    unsupported_model = "openrouter/example/no-tools"
    supported_model = "openai/gpt-5.4-mini"
    set_catalog_model_specs(
        overrides={},
        discovered={
            unsupported_model: ModelSpec(
                provider="openrouter",
                name="No tools",
                context_window=128000,
                cost_per_1k_tokens={"input": 0.001, "output": 0.001},
                supported_sampling_params=frozenset(),
                released_at="2026-07-13",
                catalog_source="openrouter",
            )
        },
        snapshot_id="catalog:no-tools",
    )
    policy = TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset({"openai", "openrouter"}),
        allowed_models=frozenset({supported_model, unsupported_model}),
    )

    class _TenantService:
        async def get_model_policy_with_helpers(
            self,
            _tenant_name: str,
        ) -> tuple[TenantModelPolicy, dict[str, str | None]]:
            return policy, default_agentflow_helper_models()

        async def resolve_model_pricing_details(
            self,
            _tenant_name: str,
            model_ids: list[str],
            *,
            credential_mode: str,
        ) -> dict[str, ResolvedModelPricing]:
            del credential_mode
            return {model_id: ResolvedModelPricing(priceable=True) for model_id in model_ids}

    monkeypatch.setattr(meta, "get_tenant_llm_service", lambda: _TenantService())
    monkeypatch.setattr(meta, "resolve_provider_model_access", _allow_provider_access)

    models = await meta.list_available_models(
        scope="tenant",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    assert [model["id"] for model in models] == [supported_model]
    assert models[0]["capabilities"]["supportsTools"] is True
    assert models[0]["capabilities"]["supportsJsonSchemaResponseFormat"] is True
    assert models[0]["capabilities"]["supportedSamplingParameters"] == [
        "frequency_penalty",
        "presence_penalty",
        "temperature",
    ]
    assert models[0]["capabilityContractVersion"] == 2
    assert models[0]["capabilities"]["samplingConstraints"]["temperature"] == {
        "minimum": "1",
        "maximum": "1",
        "minimum_inclusive": True,
        "maximum_inclusive": True,
        "default": "1",
    }
    assert "supportsSamplingParameters" not in models[0]["capabilities"]
    assert "supportsTopP" not in models[0]["capabilities"]


async def test_model_payload_publishes_exclusive_top_p_constraint() -> None:
    model_id = "test/restricted-top-p"
    set_catalog_model_specs(
        overrides={},
        discovered={
            model_id: ModelSpec(
                name="Restricted Top P",
                context_window=128000,
                provider="test",
                supports_tools=True,
                supported_sampling_params=frozenset({"top_p"}),
                top_p_min=0.99,
                top_p_max=1.0,
                top_p_max_inclusive=False,
                released_at="2026-09-01",
            )
        },
        snapshot_id="catalog:restricted-top-p",
    )
    payload = meta._model_info_dict(model_id)

    assert payload is not None
    assert payload["capabilityContractVersion"] == 2
    assert payload["capabilities"]["samplingConstraints"]["top_p"] == {
        "minimum": "0.99",
        "maximum": "1",
        "minimum_inclusive": True,
        "maximum_inclusive": False,
        "default": "0.99",
    }


async def test_tenant_model_selector_keeps_unpriceable_model_visible_with_a_reason(monkeypatch) -> None:
    """A pricing failure must annotate the model, never delete it from the picker."""
    priced_model = "openai/gpt-5.4-mini"
    unpriced_model = "openai/gpt-5.4-nano"
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset({"openai"}),
        allowed_models=frozenset({priced_model, unpriced_model}),
        enabled_models=frozenset({priced_model, unpriced_model}),
    )
    # The catalog gate is fail-closed by default; this test exercises tenant
    # pricing filtering, so it opts into a ready catalog explicitly.
    set_model_catalog_ready(True)

    class _TenantService:
        async def get_model_policy_with_helpers(
            self,
            _tenant_name: str,
        ) -> tuple[TenantModelPolicy, dict[str, str | None]]:
            return policy, default_agentflow_helper_models()

        async def resolve_model_pricing_details(
            self,
            _tenant_name: str,
            model_ids: list[str],
            *,
            credential_mode: str,
        ) -> dict[str, ResolvedModelPricing]:
            assert credential_mode == "platform"
            return {model_id: ResolvedModelPricing(priceable=model_id == priced_model) for model_id in model_ids}

    monkeypatch.setattr(meta, "get_tenant_llm_service", lambda: _TenantService())
    monkeypatch.setattr(meta, "resolve_provider_model_access", _allow_provider_access)

    models = await meta.list_available_models(
        scope="tenant",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    by_id = {model["id"]: model for model in models}
    assert set(by_id) == {priced_model, unpriced_model}
    assert by_id[priced_model]["available"] is True
    assert by_id[priced_model]["availabilityReason"] is None
    assert by_id[priced_model]["pricingMode"] == "rate_card"
    assert by_id[unpriced_model]["available"] is False
    assert by_id[unpriced_model]["pricingMode"] == "unavailable"
    assert "platform" in by_id[unpriced_model]["availabilityReason"]


async def test_model_payload_sends_unpublished_rates_as_null() -> None:
    """An unpublished bucket is a fact about the model, not a missing field.

    Billing fails closed on a ``None`` rate, so the payload states it rather
    than dropping the key — key absence is indistinguishable from a client
    reading an older response shape.
    """
    model_id = "openrouter/example/partial-pricing"
    set_catalog_model_specs(
        overrides={},
        discovered={
            model_id: ModelSpec(
                provider="openrouter",
                name="Partial pricing",
                context_window=128000,
                cost_per_1k_tokens={
                    "input": Decimal("0.001"),
                    "output": Decimal("0.002"),
                    "cache_write": None,
                },
                supported_sampling_params=frozenset(),
                released_at="2026-08-22",
                catalog_source="openrouter",
            )
        },
        snapshot_id="catalog:partial-pricing",
    )

    payload = meta._model_info_dict(model_id)

    assert payload is not None
    assert payload["costPer1kTokens"] == {"input": 0.001, "output": 0.002, "cache_write": None}
    assert payload["costPer1kTokensExact"] == {"input": "0.001", "output": "0.002", "cache_write": None}
