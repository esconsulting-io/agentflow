"""Cross-layer completeness contract for provider catalog -> both model APIs."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import llm, meta
from config import settings as config_settings
import framework.llm.model_catalog as model_catalog
from framework.llm.model_catalog import ModelCatalogService
from framework.llm.model_registry import (
    clear_spec_overrides,
    get_agentflow_model_catalog_ids,
    get_model_access_catalog_ids,
)
from framework.services.tenant_llm_service import ResolvedModelPricing
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.component, pytest.mark.regression, pytest.mark.mock_only]

_CATALOG_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "model_catalog"
_LITELLM_MAP = json.loads((_CATALOG_FIXTURES / "litellm_map_excerpt.json").read_text(encoding="utf-8"))
_OPENROUTER_PAYLOAD = json.loads((_CATALOG_FIXTURES / "openrouter_laguna_models.json").read_text(encoding="utf-8"))
_LAGUNA_IDS = {f"openrouter/{entry['id']}" for entry in _OPENROUTER_PAYLOAD["data"]}


async def _admin_principal():
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|catalog-completeness"),
        email="catalog-admin@example.com",
        tenant_name="tenant-a",
        principal_type="user",
        token_scopes=["agentflow:admin"],
    )


@pytest.fixture(autouse=True)
def _catalog_isolation(monkeypatch, tmp_path):
    monkeypatch.setattr(config_settings, "MODEL_CATALOG_SNAPSHOT_PATH", str(tmp_path / "catalog.json"))
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "")
    monkeypatch.setattr(model_catalog, "_MIN_LITELLM_MAP_ENTRIES", 1)
    monkeypatch.setattr(model_catalog, "_MIN_OPENROUTER_MODEL_ENTRIES", 1)
    monkeypatch.setattr(model_catalog, "_MIN_XAI_MODEL_ENTRIES", 1)
    monkeypatch.setattr(model_catalog, "_MIN_PRICED_MODEL_COVERAGE", 0.0)
    yield


def test_captured_openrouter_catalog_survives_persistence_and_matches_both_model_apis(monkeypatch):
    openrouter_models = {entry["id"]: entry for entry in _OPENROUTER_PAYLOAD["data"]}
    unknown_metadata_id = "openrouter/provider/metadata-pending"
    openrouter_models["provider/metadata-pending"] = {
        "id": "provider/metadata-pending",
        "pricing": {"prompt": "0.000001", "completion": "0.000002"},
    }

    async def fetch_litellm(_client):
        return dict(_LITELLM_MAP), "captured-litellm-ref"

    async def fetch_openrouter(_client, *, api_key=None):
        return openrouter_models

    async def no_xai(_client, *, api_key=None):
        return None

    async def no_cross_check(_client):
        return None

    monkeypatch.setattr(model_catalog, "_fetch_litellm_map", fetch_litellm)
    monkeypatch.setattr(model_catalog, "resolve_platform_provider_api_key", AsyncMock(return_value=None))
    monkeypatch.setattr(model_catalog, "_fetch_openrouter_models", fetch_openrouter)
    monkeypatch.setattr(model_catalog, "_fetch_xai_models", no_xai)
    monkeypatch.setattr(model_catalog, "_fetch_models_dev", no_cross_check)
    monkeypatch.setattr(model_catalog, "fetch_bedrock_price_list", no_cross_check)

    built = asyncio.run(ModelCatalogService().refresh())
    assert built.available_model_ids >= _LAGUNA_IDS

    clear_spec_overrides()
    restarted = ModelCatalogService()
    assert restarted.load_persisted_snapshot() is True
    expected_invocable_ids = set(get_agentflow_model_catalog_ids())
    expected_visible_ids = set(get_model_access_catalog_ids())
    assert expected_invocable_ids >= _LAGUNA_IDS
    assert unknown_metadata_id in expected_visible_ids
    assert unknown_metadata_id not in expected_invocable_ids

    app = FastAPI()
    app.include_router(llm.router)
    app.include_router(meta.router, prefix="/api/v1")
    app.dependency_overrides[llm.get_current_principal] = _admin_principal
    app.dependency_overrides[meta.get_current_user] = _admin_principal
    tenant_service = MagicMock()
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
        llm,
        "resolve_provider_model_access",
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
    assert options_ids == expected_visible_ids
    assert models_ids == expected_invocable_ids
    assert _LAGUNA_IDS <= models_ids <= options_ids
    assert unknown_metadata_id in options_ids
