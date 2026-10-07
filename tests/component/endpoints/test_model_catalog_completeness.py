"""Cross-layer completeness contract for code-owned model registry -> both model APIs."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import llm, meta
from config import settings as config_settings
from framework.llm.model_registry import (
    get_agentflow_model_catalog_ids,
    get_model_access_catalog_ids,
    get_supported_embedding_model_ids,
)
from framework.services.tenant_llm_service import ResolvedModelPricing
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.component, pytest.mark.regression, pytest.mark.mock_only]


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
    expected_invocable_ids = set(get_agentflow_model_catalog_ids())
    embedding_ids = set(get_supported_embedding_model_ids())
    expected_visible_ids = set(get_model_access_catalog_ids()) | embedding_ids
    assert expected_invocable_ids
    assert expected_invocable_ids <= expected_visible_ids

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
    assert {
        item["id"] for item in options_response.json()["agentflow_catalog_models"] if item["category"] == "embedding"
    } == embedding_ids
    assert models_ids == expected_invocable_ids
    assert models_ids <= options_ids
