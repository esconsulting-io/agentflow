"""Cross-layer completeness contract for code-owned model registry -> both model APIs."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import llm, meta
from config import settings as config_settings
from framework.llm.model_registry import (
    get_decision_model_ids,
    get_image_generation_model_ids,
    get_model_catalog_ids,
    get_supported_embedding_model_ids,
)
from framework.llm.operation_catalog import SUPPORTED_RERANK_MODEL_IDS
from framework.services.tenant_llm_service import ResolvedModelPricing, TenantModelPolicy
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import helper_assignments


async def _admin_principal():
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|catalog-completeness"),
        email="catalog-admin@example.com",
        tenant_name="tenant-a",
        principal_type="user",
        token_scopes=["agentflow:admin"],
    )


@pytest.mark.parametrize("control_url", ["", "postgresql://unreachable.invalid/retired"])
def test_code_owned_catalog_matches_both_model_apis_without_control_database(monkeypatch, control_url):
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", control_url)
    expected_invocable_ids = set(get_model_catalog_ids(agent_invocable=True))
    embedding_ids = set(get_supported_embedding_model_ids())
    image_ids = set(get_image_generation_model_ids())
    expected_visible_ids = (
        set(get_model_catalog_ids(agent_invocable=False))
        | embedding_ids
        | image_ids
        | set(get_decision_model_ids())
        | set(SUPPORTED_RERANK_MODEL_IDS)
    )
    assert expected_invocable_ids
    assert expected_invocable_ids <= expected_visible_ids

    app = FastAPI()
    app.include_router(llm.router)
    app.include_router(meta.router, prefix="/api/v1")
    app.dependency_overrides[llm.get_current_principal] = _admin_principal
    app.dependency_overrides[meta.get_current_user] = _admin_principal
    tenant_service = MagicMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
    tenant_service.get_tenant_bedrock_discovered_model_ids = AsyncMock(return_value=frozenset())
    tenant_service.get_bedrock_accessible_model_ids = AsyncMock(
        side_effect=lambda _tenant_id, **_kwargs: frozenset(
            model_id for model_id in expected_invocable_ids if model_id.startswith("bedrock/")
        )
    )
    tenant_service.resolve_model_pricing_availability = AsyncMock(
        side_effect=lambda _tenant_id, model_ids, **_kwargs: dict.fromkeys(model_ids, True)
    )
    tenant_service.resolve_model_pricing_details = AsyncMock(
        side_effect=lambda _tenant_id, model_ids, **_kwargs: {
            model_id: ResolvedModelPricing(priceable=True) for model_id in model_ids
        }
    )
    monkeypatch.setattr(
        "framework.llm.provider_model_access.resolve_provider_model_access",
        AsyncMock(
            side_effect=lambda **kwargs: {
                model_id: llm.ProviderModelAccess(accessible=True) for model_id in kwargs["model_ids"]
            }
        ),
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    client = TestClient(app)
    options_response = client.get("/llm/config/model-options")
    models_response = client.get("/api/v1/models", params={"scope": "catalog"})

    assert options_response.status_code == 200
    assert models_response.status_code == 200
    options_ids = {item["id"] for item in options_response.json()["agentflow_catalog_models"]}
    models_ids = {item["id"] for item in models_response.json()}
    image_26_ids = {"openai/gpt-image-2.6-flare", "openai/gpt-image-2.6-sunburst"}
    assert image_26_ids <= options_ids
    assert image_26_ids.isdisjoint(models_ids)  # The chat picker must never offer image-only models.
    assert "openai/gpt-image-1.5" not in options_ids | models_ids
    image_options = {
        item["id"]: item for item in options_response.json()["agentflow_catalog_models"] if item["id"] in image_26_ids
    }
    for option in image_options.values():
        assert option["category"] == "image_generation"
        assert option["image_generation"]["qualities"] == ["low", "medium", "high", "xhigh", "max"]
        assert option["image_generation"]["image_output_cost_per_1k_tokens"] == "0.030"
    restored_openrouter_ids = {
        "openrouter/nvidia/nemotron-3.5-lightning",
        "openrouter/qwen/qwen3.5-122b-a10b",
        "openrouter/qwen/qwen3.5-397b-a17b",
    }
    assert restored_openrouter_ids <= options_ids
    assert restored_openrouter_ids <= models_ids
    current_release_ids = {
        "openai/gpt-6-astra",
        "openai/gpt-6.1-sol",
        "openai/gpt-6-luna",
        "openai/gpt-6.2-astra",
        "openai/gpt-6.2-sol",
        "openai/gpt-6.1-terra",
        "anthropic/claude-fable-5-1",
        "anthropic/claude-fable-5-2",
        "anthropic/claude-opus-5-5",
        "anthropic/claude-sonnet-5-5",
        "anthropic/claude-haiku-5-5",
        "gemini/gemini-3.8-flash",
        "gemini/gemini-3.5-flash-lite",
        "xai/grok-4.7",
    }
    assert current_release_ids <= models_ids
    assert current_release_ids <= options_ids
    models_by_id = {item["id"]: item for item in models_response.json()}
    for model_id in current_release_ids:
        capabilities = models_by_id[model_id]["capabilities"]
        assert capabilities["supportsJsonObjectResponseFormat"] is model_id.startswith("openai/")
        assert capabilities["supportsJsonSchemaResponseFormat"] is True
    for model_id in current_release_ids - {"openai/gpt-6-luna", "openai/gpt-6.1-terra", "anthropic/claude-haiku-5-5"}:
        assert models_by_id[model_id]["capabilities"]["reasoning"]["supports_disabled"] is False
        assert "none" not in models_by_id[model_id]["supportedReasoningEfforts"]
    assert models_by_id["openai/gpt-6.1-sol"]["costPer1kTokensExact"] == {
        "input": "0.002",
        "output": "0.01",
        "cached": "0.0001",
        "cache_write": "0.0025",
    }
    assert models_by_id["gemini/gemini-3.8-flash"]["supportedReasoningEfforts"] == ["low", "medium", "high"]
    assert models_by_id["anthropic/claude-haiku-5-5"]["maxTokens"] == 128000
    assert models_by_id["xai/grok-4.7"]["maxTokens"] == 500000

    tenant_policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset({"openai", "anthropic", "google", "xai", "openrouter"}),
        allowed_models=frozenset(expected_invocable_ids),
        # Existing tenants use their saved selection, independent of new defaults.
        enabled_models=frozenset({"openai/gpt-5.4"}),
    )
    tenant_service.get_model_configuration_snapshot = AsyncMock(
        return_value=([], tenant_policy, helper_assignments("openai/gpt-5.4-mini"))
    )
    monkeypatch.setattr(meta, "get_tenant_llm_service", lambda: tenant_service)
    tenant_response = client.get("/api/v1/models")
    assert tenant_response.status_code == 200
    assert current_release_ids.isdisjoint(item["id"] for item in tenant_response.json())
    enabled_policy = TenantModelPolicy(
        mode="platform",
        configured_providers=tenant_policy.configured_providers,
        allowed_models=tenant_policy.allowed_models,
        enabled_models=frozenset(current_release_ids | restored_openrouter_ids),
    )
    tenant_service.get_model_configuration_snapshot.return_value = (
        [],
        enabled_policy,
        helper_assignments("openai/gpt-5.4-mini"),
    )
    enabled_response = client.get("/api/v1/models")
    assert enabled_response.status_code == 200
    assert {item["id"] for item in enabled_response.json() if item["available"]} == (
        current_release_ids | restored_openrouter_ids
    )
    assert options_ids == expected_visible_ids
    assert {
        item["id"] for item in options_response.json()["agentflow_catalog_models"] if item["category"] == "embedding"
    } == embedding_ids
    assert {
        item["id"] for item in options_response.json()["agentflow_catalog_models"] if item["category"] == "rerank"
    } == set(SUPPORTED_RERANK_MODEL_IDS)
    assert {
        item["id"]
        for item in options_response.json()["agentflow_catalog_models"]
        if item["category"] == "image_generation"
    } == image_ids
    assert models_ids == expected_invocable_ids
    assert models_ids <= options_ids
