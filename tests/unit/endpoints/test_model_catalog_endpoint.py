"""Contract tests for the installation model-catalog endpoints.

Route functions are called directly (same pattern as the other endpoint
tests). Catalog status remains tenant-admin readable; pricing mutations are removed.
"""

import json
from pathlib import Path

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

import app.endpoints.model_catalog as model_catalog_endpoint
from app.endpoints.model_catalog import (
    CatalogStatusResponse,
    get_model_catalog_status,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
import framework.llm.model_catalog as model_catalog
from framework.llm.model_catalog import ModelCatalogService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.mock_only, pytest.mark.unit, pytest.mark.asyncio]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "model_catalog"
_LITELLM_MAP = json.loads((_FIXTURES / "litellm_map_excerpt.json").read_text())
_OPENROUTER_MODELS = {
    entry["id"]: entry for entry in json.loads((_FIXTURES / "openrouter_laguna_models.json").read_text())["data"]
}
_CATALOG_MANAGE_SCOPE = "agentflow:model-catalog:manage"


@pytest.fixture(autouse=True)
def _stub_rate_card_store(monkeypatch):
    """Never reach the control-database rate-card store from a catalog refresh."""
    from framework.billing import provider_rate_cards

    async def persist_rate_card(_card):
        return None

    monkeypatch.setattr(provider_rate_cards, "insert_provider_rate_card", persist_rate_card)


def _principal(
    *,
    subject: str = "auth0|catalog-user",
    principal_type: str = "user",
    token_scopes: list[str] | None = None,
) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(subject, kind="service" if principal_type == "machine" else "human"),
        tenant_name="tenant-a",
        principal_type=principal_type,
        token_scopes=token_scopes or [],
    )


def _tenant_admin(*, principal_type: str = "user") -> AuthenticatedPrincipal:
    return _principal(principal_type=principal_type, token_scopes=["agentflow:admin"])


def _catalog_manager(*, principal_type: str = "user") -> AuthenticatedPrincipal:
    return _principal(principal_type=principal_type, token_scopes=[_CATALOG_MANAGE_SCOPE])


def _dev_bypass_user() -> AuthenticatedPrincipal:
    return _principal(subject="dev|local-dev-user")


@pytest.fixture()
def service(monkeypatch, tmp_path) -> ModelCatalogService:
    """A fresh service wired to fixture data, installed as the endpoint singleton."""

    async def fake_litellm(client):
        return dict(_LITELLM_MAP), "abc123def456"

    async def fake_none(client, **_kwargs):
        return None

    async def fake_openrouter(client, *, api_key=None):
        return dict(_OPENROUTER_MODELS)

    async def no_platform_key(_provider, *, secrets_manager):
        return None

    monkeypatch.setattr(model_catalog, "_fetch_litellm_map", fake_litellm)
    monkeypatch.setattr(model_catalog, "resolve_platform_provider_api_key", no_platform_key)
    monkeypatch.setattr(model_catalog, "_fetch_xai_models", fake_none)
    monkeypatch.setattr(model_catalog, "_fetch_openrouter_models", fake_openrouter)
    monkeypatch.setattr(model_catalog, "_fetch_models_dev", fake_none)
    monkeypatch.setattr(model_catalog, "fetch_bedrock_price_list", fake_none)
    monkeypatch.setattr(model_catalog, "_MIN_LITELLM_MAP_ENTRIES", 1)
    monkeypatch.setattr(model_catalog, "_MIN_OPENROUTER_MODEL_ENTRIES", 1)
    monkeypatch.setattr(model_catalog, "_MIN_PRICED_MODEL_COVERAGE", 0.0)
    monkeypatch.setattr(
        model_catalog.config_settings,
        "MODEL_CATALOG_SNAPSHOT_PATH",
        str(tmp_path / "model_catalog_snapshot.json"),
    )
    monkeypatch.setattr(model_catalog.config_settings, "MODEL_CATALOG_LITELLM_PROJECTION_ENABLED", False)
    instance = ModelCatalogService()
    monkeypatch.setattr(model_catalog_endpoint, "get_model_catalog_service", lambda: instance)
    return instance


async def test_status_rejects_non_admin_principal(service):
    with pytest.raises(HTTPException) as exc:
        await get_model_catalog_status(current_user=_principal())
    assert exc.value.status_code == 403
    assert exc.value.detail == "This endpoint requires a tenant admin principal."


async def test_status_before_first_refresh_reports_code_registry(service):
    response = await get_model_catalog_status(current_user=_tenant_admin())
    assert isinstance(response, CatalogStatusResponse)
    assert response.auto_refresh_enabled is False
    assert response.litellm_projection_enabled is False
    assert response.source_versions["code_model_catalog"]
    assert response.snapshot_active is False
    assert response.snapshot_id is None
    assert response.fetched_at is None
    assert response.snapshot_age_seconds is None
    assert response.snapshot_stale is False
    assert response.catalog_ready is True
    assert response.database_revision == 0
    assert response.last_refresh_error is None
    assert response.last_refresh_succeeded_at is None
    assert response.refresh_interval_seconds > 0
    assert response.applied_count == 0
    assert response.discovered_count == 0
    assert response.persisted_snapshot_loaded is False
    assert response.persisted_snapshot_last_error is None
    assert response.persisted_snapshot_readable_schema_versions == [7, 8]
    assert response.persisted_snapshot_write_schema_version == 7
    assert response.rollback_available is False
    assert response.drift == []


async def test_status_response_rejects_unmodeled_service_fields(service):
    status = service.status()
    status["unmodeled_runtime_state"] = "would otherwise be silently dropped"

    with pytest.raises(ValidationError, match="unmodeled_runtime_state"):
        CatalogStatusResponse.model_validate(status)


async def test_status_response_exposes_projection_conflicts_without_schema_drift(service):
    status = service.status()
    status["litellm_projection"] = {
        "metadata": {
            "snapshot_id": "catalog:test",
            "fetched_at": "2026-08-21T00:00:00+00:00",
            "provenance": {"openrouter/example/model": "openrouter"},
            "source_versions": {"openrouter": "models:example"},
        },
        "added_keys": ["openrouter/example/model"],
        "replaced_keys": [],
        "unchanged_keys": [],
        "removed_keys": [],
        "conflicted_keys": ["openrouter/example/conflict"],
        "managed_keys": ["openrouter/example/model"],
    }

    response = CatalogStatusResponse.model_validate(status)

    assert response.model_dump() == status
    assert response.litellm_projection is not None
    assert response.litellm_projection.conflicted_keys == ["openrouter/example/conflict"]


async def test_pricing_mutation_routes_are_removed():
    from app.endpoints.model_catalog import router

    assert {route.path for route in router.routes} == {"/llm/catalog"}
