"""Contract tests for the installation model-catalog endpoints.

Route functions are called directly (same pattern as the other endpoint
tests). Catalog status remains tenant-admin readable, while installation-global
mutations require their dedicated signed scope or the explicit dev bypass.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from pathlib import Path

from fastapi import HTTPException
from pydantic import ValidationError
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
import framework.llm.model_catalog_store as model_catalog_store
from framework.llm.model_registry import clear_spec_overrides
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


@pytest.mark.parametrize("route", [refresh_model_catalog, rollback_model_catalog])
@pytest.mark.parametrize("principal_type", ["user", "machine"])
async def test_catalog_mutations_reject_ordinary_tenant_admin(route, principal_type, service):
    with pytest.raises(HTTPException) as exc:
        await route(current_user=_tenant_admin(principal_type=principal_type))
    assert exc.value.status_code == 403
    assert exc.value.detail == "This endpoint requires the agentflow:model-catalog:manage scope."


@pytest.mark.parametrize("principal_type", ["user", "machine"])
async def test_refresh_accepts_scoped_user_or_machine_operator(principal_type, service):
    response = await refresh_model_catalog(current_user=_catalog_manager(principal_type=principal_type))

    assert response.snapshot_active is True


async def test_refresh_accepts_explicit_dev_bypass(service):
    response = await refresh_model_catalog(current_user=_dev_bypass_user())

    assert response.snapshot_active is True


async def test_catalog_http_surface_preserves_documented_admin_routes():
    catalog_routes = [route for route in model_catalog_endpoint.router.routes if route.path.startswith("/llm/catalog")]

    assert [(route.path, route.methods) for route in catalog_routes] == [
        ("/llm/catalog", {"GET"}),
        ("/llm/catalog/refresh", {"POST"}),
        ("/llm/catalog/rollback", {"POST"}),
    ]


async def test_status_before_first_refresh_reports_code_registry(service):
    response = await get_model_catalog_status(current_user=_tenant_admin())
    assert isinstance(response, CatalogStatusResponse)
    assert response.model_dump() == service.status()
    assert response.snapshot_active is False
    assert response.snapshot_id is None
    assert response.fetched_at is None
    assert response.snapshot_age_seconds is None
    assert response.snapshot_stale is False
    assert response.catalog_ready is False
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


async def test_refresh_applies_snapshot_and_returns_status(service):
    response = await refresh_model_catalog(current_user=_catalog_manager())
    assert response.model_dump().keys() == service.status().keys()
    assert response.snapshot_active is True
    assert response.snapshot_id == service.active_snapshot_id
    assert response.snapshot_id is not None and response.snapshot_id.startswith("catalog:")
    assert response.snapshot_age_seconds is not None
    assert response.snapshot_stale is False
    assert response.refresh_interval_seconds > 0
    assert response.applied_count == 10
    assert response.discovered_count == 3
    assert response.source_versions["litellm"] == "abc123def456"
    assert response.litellm_projection_enabled is False
    assert response.litellm_projection is None
    assert response.litellm_projection_error is None
    assert response.persisted_snapshot_path.endswith("model_catalog_snapshot.json")
    # Drift is reported per model with the source whose rates produced it. The
    # OpenRouter Laguna fixture no longer appears here because the code rates
    # were corrected to the published numbers it carries -- agreement is not
    # drift. The xAI models still move, so they are what this asserts.
    drift_models = {entry.model for entry in response.drift}
    assert "xai/grok-3" in drift_models
    grok = next(entry for entry in response.drift if entry.model == "xai/grok-3")
    assert grok.provenance == "code_pricing+litellm_metadata"


async def test_refresh_failure_returns_502_with_active_snapshot(service, monkeypatch):
    active = await refresh_model_catalog(current_user=_catalog_manager())

    async def broken_refresh():
        raise ModelCatalogRefreshError("provider catalog fetch failed: boom")

    monkeypatch.setattr(service, "refresh", broken_refresh)

    with pytest.raises(HTTPException) as exc:
        await refresh_model_catalog(current_user=_catalog_manager())

    assert exc.value.status_code == 502
    assert exc.value.detail == {
        "error": "Model catalog refresh failed: provider catalog fetch failed: boom",
        "active_snapshot_id": active.snapshot_id,
    }


async def test_refresh_disabled_returns_409(service, monkeypatch):
    async def disabled_refresh():
        raise ModelCatalogDisabledError("Model catalog auto-refresh is disabled")

    monkeypatch.setattr(service, "refresh", disabled_refresh)

    with pytest.raises(HTTPException) as exc:
        await refresh_model_catalog(current_user=_catalog_manager())

    assert exc.value.status_code == 409
    assert exc.value.detail == "Model catalog auto-refresh is disabled"


@pytest.mark.parametrize(
    ("operation", "error", "expected_status"),
    [
        ("refresh", ModelCatalogDisabledError, 409),
        ("refresh", ModelCatalogRefreshError, 502),
        ("rollback", ModelCatalogRefreshError, 502),
    ],
)
async def test_catalog_mutation_errors_redact_exception_secrets(
    service,
    monkeypatch,
    operation,
    error,
    expected_status,
):
    secret = "sk-catalog-secret-1234567890"  # pragma: allowlist secret

    async def fail():
        raise error(f"provider rejected api_key={secret}")

    monkeypatch.setattr(service, "refresh" if operation == "refresh" else "rollback_with_persistence", fail)
    route = refresh_model_catalog if operation == "refresh" else rollback_model_catalog

    with pytest.raises(HTTPException) as exc:
        await route(current_user=_catalog_manager())

    assert exc.value.status_code == expected_status
    assert secret not in str(exc.value.detail)
    assert "api_key=[REDACTED]" in str(exc.value.detail)


async def test_rollback_without_previous_returns_409(service):
    with pytest.raises(HTTPException) as exc:
        await rollback_model_catalog(current_user=_catalog_manager())

    assert exc.value.status_code == 409
    assert exc.value.detail == "No previous catalog snapshot to roll back to"


async def test_rollback_returns_previous_persisted_snapshot_status(service, monkeypatch):
    first = await refresh_model_catalog(current_user=_catalog_manager())

    async def fake_litellm_second(client):
        return dict(_LITELLM_MAP), "secondref0002"

    monkeypatch.setattr(model_catalog, "_fetch_litellm_map", fake_litellm_second)
    second = await refresh_model_catalog(current_user=_catalog_manager())
    assert second.snapshot_id != first.snapshot_id
    assert second.rollback_available is True

    rolled_back = await rollback_model_catalog(current_user=_catalog_manager())

    assert rolled_back.snapshot_id == first.snapshot_id
    assert rolled_back.rollback_available is True


async def test_rollback_persistence_failure_returns_502_with_active_snapshot(service, monkeypatch):
    active = await refresh_model_catalog(current_user=_catalog_manager())

    async def broken_rollback():
        raise ModelCatalogRefreshError("global catalog rollback commit failed")

    monkeypatch.setattr(service, "rollback_with_persistence", broken_rollback)

    with pytest.raises(HTTPException) as exc:
        await rollback_model_catalog(current_user=_catalog_manager())

    assert exc.value.status_code == 502
    assert exc.value.detail == {
        "error": "Model catalog rollback failed: global catalog rollback commit failed",
        "active_snapshot_id": active.snapshot_id,
    }


async def test_refresh_route_converges_to_global_cas_winner(service, monkeypatch):
    async def winner_litellm(client):
        return dict(_LITELLM_MAP), "concurrent-winner-ref"

    monkeypatch.setattr(model_catalog, "_fetch_litellm_map", winner_litellm)
    winner = await ModelCatalogService().refresh()
    winner_payload = model_catalog._catalog_snapshot_to_payload(winner)
    clear_spec_overrides()

    async def route_candidate_litellm(client):
        return dict(_LITELLM_MAP), "stale-route-candidate"

    @asynccontextmanager
    async def acquired_refresh_lease():
        yield True

    expected_revisions: list[int] = []

    async def lose_commit(payload, *, expected_revision, provider_rate_cards):
        expected_revisions.append(expected_revision)
        assert provider_rate_cards
        assert payload["snapshot"]["snapshot_id"] != winner.snapshot_id
        return model_catalog_store.CatalogCommitResult(
            False,
            model_catalog_store.CatalogStoreState(
                winner_payload,
                5,
                datetime.now(timezone.utc),
            ),
        )

    monkeypatch.setattr(model_catalog, "_fetch_litellm_map", route_candidate_litellm)
    monkeypatch.setattr(model_catalog_store, "database_catalog_persistence_configured", lambda: True)
    monkeypatch.setattr(model_catalog_store, "model_catalog_refresh_lease", acquired_refresh_lease)
    monkeypatch.setattr(model_catalog_store, "commit_model_catalog_snapshot", lose_commit)

    response = await refresh_model_catalog(current_user=_catalog_manager())

    assert expected_revisions == [0]
    assert response.snapshot_id == winner.snapshot_id
    assert response.database_revision == 5
    assert response.persisted_snapshot_path == "database:model_catalog_snapshots"


async def test_refresh_and_rollback_routes_commit_global_catalog_head(service, monkeypatch):
    @asynccontextmanager
    async def acquired_refresh_lease():
        yield True

    revision = 0
    history: list[dict[str, object]] = []
    commit_revisions: list[int] = []
    rollback_revisions: list[int] = []

    async def commit(payload, *, expected_revision, provider_rate_cards):
        nonlocal revision
        commit_revisions.append(expected_revision)
        assert expected_revision == revision
        assert provider_rate_cards
        revision += 1
        stored = dict(payload)
        history.append(stored)
        return model_catalog_store.CatalogCommitResult(
            True,
            model_catalog_store.CatalogStoreState(stored, revision, datetime.now(timezone.utc)),
        )

    async def rollback(*, expected_revision):
        nonlocal revision
        rollback_revisions.append(expected_revision)
        assert expected_revision == revision
        revision += 1
        return model_catalog_store.CatalogCommitResult(
            True,
            model_catalog_store.CatalogStoreState(history[-2], revision, datetime.now(timezone.utc)),
        )

    monkeypatch.setattr(model_catalog_store, "database_catalog_persistence_configured", lambda: True)
    monkeypatch.setattr(model_catalog_store, "model_catalog_refresh_lease", acquired_refresh_lease)
    monkeypatch.setattr(model_catalog_store, "commit_model_catalog_snapshot", commit)
    monkeypatch.setattr(model_catalog_store, "rollback_model_catalog_head", rollback)

    first = await refresh_model_catalog(current_user=_catalog_manager())

    async def second_litellm(client):
        return dict(_LITELLM_MAP), "global-second-ref"

    monkeypatch.setattr(model_catalog, "_fetch_litellm_map", second_litellm)
    second = await refresh_model_catalog(current_user=_catalog_manager())
    rolled_back = await rollback_model_catalog(current_user=_catalog_manager())

    assert first.snapshot_id != second.snapshot_id
    assert rolled_back.snapshot_id == first.snapshot_id
    assert rolled_back.database_revision == 3
    assert rolled_back.persisted_snapshot_path == "database:model_catalog_snapshots"
    assert commit_revisions == [0, 1]
    assert rollback_revisions == [2]
