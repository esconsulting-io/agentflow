"""Contract tests for the /llm/catalog admin endpoints.

Route functions are called directly (same pattern as the other endpoint
tests); the admin path uses the ``dev|local-dev-user`` bypass principal so
``require_tenant_admin_principal`` short-circuits without a signed Auth0 token.
"""

import json
from pathlib import Path

from fastapi import HTTPException
import pytest

import app.endpoints.model_catalog as model_catalog_endpoint
from app.endpoints.model_catalog import (
    CatalogStatusResponse,
    get_model_catalog_status,
    refresh_model_catalog,
    rollback_model_catalog,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
import framework.llm.model_catalog as model_catalog
from framework.llm.model_catalog import ModelCatalogDisabledError, ModelCatalogRefreshError, ModelCatalogService
from framework.llm.model_registry import clear_spec_overrides
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.mock_only, pytest.mark.unit, pytest.mark.asyncio]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "model_catalog"
_LITELLM_MAP = json.loads((_FIXTURES / "litellm_map_excerpt.json").read_text())


@pytest.fixture(autouse=True)
def _clean_overrides():
    """Catalog overrides are module-global; never leak them into other test files."""
    clear_spec_overrides()
    yield
    clear_spec_overrides()


def _user(*, admin: bool = True) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user") if admin else canonical_test_user_id("auth0|non-admin"),
        tenant_name="tenant-a",
        principal_type="user",
        token_scopes=[],
    )


@pytest.fixture()
def service(monkeypatch, tmp_path) -> ModelCatalogService:
    """A fresh service wired to fixture data, installed as the endpoint singleton."""

    async def fake_litellm(client):
        return dict(_LITELLM_MAP), "abc123def456"

    async def fake_none(client):
        return None

    monkeypatch.setattr(model_catalog, "_fetch_litellm_map", fake_litellm)
    monkeypatch.setattr(model_catalog, "_fetch_xai_models", fake_none)
    monkeypatch.setattr(model_catalog, "_fetch_openrouter_models", fake_none)
    monkeypatch.setattr(model_catalog, "_fetch_models_dev", fake_none)
    monkeypatch.setattr(model_catalog, "_MIN_LITELLM_MAP_ENTRIES", 1)
    monkeypatch.setattr(model_catalog, "_MIN_PRICED_MODEL_COVERAGE", 0.0)
    monkeypatch.setattr(
        model_catalog.config_settings,
        "MODEL_CATALOG_SNAPSHOT_PATH",
        str(tmp_path / "model_catalog_snapshot.json"),
    )
    instance = ModelCatalogService()
    monkeypatch.setattr(model_catalog_endpoint, "get_model_catalog_service", lambda: instance)
    return instance


@pytest.mark.parametrize("route", [get_model_catalog_status, refresh_model_catalog, rollback_model_catalog])
async def test_routes_reject_non_admin_principal(route, service):
    with pytest.raises(HTTPException) as exc:
        await route(current_user=_user(admin=False))
    assert exc.value.status_code == 403
    assert exc.value.detail == "This endpoint requires a tenant admin principal."


async def test_status_before_first_refresh_reports_code_registry(service):
    response = await get_model_catalog_status(current_user=_user())
    assert isinstance(response, CatalogStatusResponse)
    assert response.snapshot_active is False
    assert response.snapshot_id is None
    assert response.fetched_at is None
    assert response.snapshot_age_seconds is None
    assert response.snapshot_stale is False
    assert response.refresh_interval_seconds > 0
    assert response.applied_count == 0
    assert response.discovered_count == 0
    assert response.persisted_snapshot_loaded is False
    assert response.persisted_snapshot_last_error is None
    assert response.rollback_available is False
    assert response.drift == []


async def test_refresh_applies_snapshot_and_returns_status(service):
    response = await refresh_model_catalog(current_user=_user())
    assert response.snapshot_active is True
    assert response.snapshot_id == "litellm:abc123def456"
    assert response.snapshot_age_seconds is not None
    assert response.snapshot_stale is False
    assert response.refresh_interval_seconds > 0
    assert response.applied_count == 9
    assert response.persisted_snapshot_path.endswith("model_catalog_snapshot.json")
    drift_models = {entry.model for entry in response.drift}
    assert "anthropic/claude-sonnet-4-5-20250929" in drift_models
    sonnet = next(entry for entry in response.drift if entry.model == "anthropic/claude-sonnet-4-5-20250929")
    assert sonnet.provenance == "litellm"


async def test_refresh_failure_returns_502_with_active_snapshot(service, monkeypatch):
    await refresh_model_catalog(current_user=_user())

    async def broken_refresh():
        raise ModelCatalogRefreshError("LiteLLM map fetch failed: boom")

    monkeypatch.setattr(service, "refresh", broken_refresh)
    with pytest.raises(HTTPException) as exc:
        await refresh_model_catalog(current_user=_user())
    assert exc.value.status_code == 502
    assert exc.value.detail["active_snapshot_id"] == "litellm:abc123def456"
    assert "refresh failed" in exc.value.detail["error"]


async def test_refresh_disabled_returns_409(service, monkeypatch):
    async def disabled_refresh():
        raise ModelCatalogDisabledError("Model catalog auto-refresh is disabled")

    monkeypatch.setattr(service, "refresh", disabled_refresh)
    with pytest.raises(HTTPException) as exc:
        await refresh_model_catalog(current_user=_user())
    assert exc.value.status_code == 409


async def test_rollback_without_previous_returns_409(service):
    with pytest.raises(HTTPException) as exc:
        await rollback_model_catalog(current_user=_user())
    assert exc.value.status_code == 409


async def test_rollback_returns_previous_snapshot_status(service, monkeypatch):
    await refresh_model_catalog(current_user=_user())

    async def fake_litellm_second(client):
        return dict(_LITELLM_MAP), "secondref0002"

    monkeypatch.setattr(model_catalog, "_fetch_litellm_map", fake_litellm_second)
    second = await refresh_model_catalog(current_user=_user())
    assert second.snapshot_id == "litellm:secondref0002"
    assert second.rollback_available is True

    rolled_back = await rollback_model_catalog(current_user=_user())
    assert rolled_back.snapshot_id == "litellm:abc123def456"
    assert rolled_back.rollback_available is True
