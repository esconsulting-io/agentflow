from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.endpoints import meta
from framework.llm.helper_models import default_agentflow_helper_models
from framework.llm.model_registry import ModelSpec, clear_spec_overrides, set_catalog_model_specs
from framework.services.tenant_llm_service import TenantModelPolicy

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.mock_only, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _clean_catalog() -> None:
    clear_spec_overrides()
    yield
    clear_spec_overrides()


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

    monkeypatch.setattr(meta, "get_tenant_llm_service", lambda: _TenantService())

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
    assert "supportsSamplingParameters" not in models[0]["capabilities"]
    assert "supportsTopP" not in models[0]["capabilities"]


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
                cost_per_1k_tokens={"input": 0.001, "output": 0.002, "cache_write": None},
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
