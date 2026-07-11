from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.endpoints import recommendations
from app.endpoints.principal_guards import MACHINE_RECOMMENDATIONS_GENERATE_SCOPE
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.exceptions import ToolError
from framework.identity.principal import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(recommendations.router, prefix="/api/v1")
    return app


async def _machine_principal() -> AuthenticatedPrincipal:
    identity = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject="syncly-api-client@clients",
        kind="service",
    )
    return authenticated_principal_fixture(
        identity=identity,
        credential_identity=identity,
        email="service-user",
        tenant_name="syncly",
        name="syncly-api",
        auth0_client_id="syncly-api-client",
        token_scopes=[MACHINE_RECOMMENDATIONS_GENERATE_SCOPE],
    )


async def _unscoped_machine_principal() -> AuthenticatedPrincipal:
    identity = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject="syncly-api-client@clients",
        kind="service",
    )
    return authenticated_principal_fixture(
        identity=identity,
        credential_identity=identity,
        email="service-user",
        tenant_name="syncly",
        name="syncly-api",
        auth0_client_id="syncly-api-client",
        token_scopes=[],
    )


async def _user_principal() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="syncly",
        name="Example User",
        principal_type="user",
    )


def test_generate_runs_generator_and_returns_recs(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[recommendations.get_current_principal] = _machine_principal
    client = TestClient(app)

    monkeypatch.setattr(recommendations, "set_request_tool_context", AsyncMock())
    generate_mock = AsyncMock(
        return_value={
            "account_id": "acct-123",
            "account_name": "Acme Corp",
            "recommendations": [
                {"uuid": "rec-1", "title": "Schedule QBR", "type": "schedule_qbr_ebr"},
            ],
        }
    )
    monkeypatch.setattr(recommendations, "generate_recommendations_for_account", generate_mock)

    response = client.post("/api/v1/recommendations/generate", json={"account_id": "acct-123"})

    assert response.status_code == 200
    assert response.json() == {
        "account_id": "acct-123",
        "recommendations": [{"uuid": "rec-1", "title": "Schedule QBR", "type": "schedule_qbr_ebr"}],
    }
    # The explicit-generate endpoint always regenerates (bypasses the freshness gate).
    generate_mock.assert_awaited_once_with("acct-123", force_refresh=True)


def test_generate_rejects_user_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[recommendations.get_current_principal] = _user_principal
    client = TestClient(app)

    generate_mock = AsyncMock()
    monkeypatch.setattr(recommendations, "set_request_tool_context", AsyncMock())
    monkeypatch.setattr(recommendations, "generate_recommendations_for_account", generate_mock)

    response = client.post("/api/v1/recommendations/generate", json={"account_id": "acct-123"})

    assert response.status_code == 403
    assert response.json() == {"detail": "Recommendation generation endpoint requires a machine principal."}
    generate_mock.assert_not_awaited()


def test_generate_rejects_machine_without_scope(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[recommendations.get_current_principal] = _unscoped_machine_principal
    client = TestClient(app)

    generate_mock = AsyncMock()
    monkeypatch.setattr(recommendations, "set_request_tool_context", AsyncMock())
    monkeypatch.setattr(recommendations, "generate_recommendations_for_account", generate_mock)

    response = client.post("/api/v1/recommendations/generate", json={"account_id": "acct-123"})

    assert response.status_code == 403
    assert response.json() == {
        "detail": f"Machine token is missing required scope: {MACHINE_RECOMMENDATIONS_GENERATE_SCOPE}"
    }
    generate_mock.assert_not_awaited()


def test_generate_rejects_missing_account_id():
    app = _build_test_app()
    app.dependency_overrides[recommendations.get_current_principal] = _machine_principal
    client = TestClient(app)

    response = client.post("/api/v1/recommendations/generate", json={})

    assert response.status_code == 422


def test_generate_rejects_blank_account_id():
    app = _build_test_app()
    app.dependency_overrides[recommendations.get_current_principal] = _machine_principal
    client = TestClient(app)

    response = client.post("/api/v1/recommendations/generate", json={"account_id": ""})

    assert response.status_code == 422


def test_generate_maps_not_found_tool_error(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[recommendations.get_current_principal] = _machine_principal
    client = TestClient(app)

    monkeypatch.setattr(recommendations, "set_request_tool_context", AsyncMock())
    monkeypatch.setattr(
        recommendations,
        "generate_recommendations_for_account",
        AsyncMock(side_effect=ToolError("no prompt data", tool_name="t", error_type="NOT_FOUND")),
    )

    response = client.post("/api/v1/recommendations/generate", json={"account_id": "acct-123"})

    assert response.status_code == 404


def test_generate_maps_invalid_argument_tool_error(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[recommendations.get_current_principal] = _machine_principal
    client = TestClient(app)

    monkeypatch.setattr(recommendations, "set_request_tool_context", AsyncMock())
    monkeypatch.setattr(
        recommendations,
        "generate_recommendations_for_account",
        AsyncMock(side_effect=ToolError("bad id", tool_name="t", error_type="INVALID_ARGUMENT")),
    )

    response = client.post("/api/v1/recommendations/generate", json={"account_id": "bad id"})

    assert response.status_code == 422


def test_generate_maps_malformed_output_to_422(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[recommendations.get_current_principal] = _machine_principal
    client = TestClient(app)

    monkeypatch.setattr(recommendations, "set_request_tool_context", AsyncMock())
    monkeypatch.setattr(
        recommendations,
        "generate_recommendations_for_account",
        AsyncMock(side_effect=KeyError("recommendations")),
    )

    response = client.post("/api/v1/recommendations/generate", json={"account_id": "acct-123"})

    assert response.status_code == 422
    assert response.json() == {"detail": "Recommendation generation returned malformed data."}


def test_generate_maps_unexpected_error_to_clean_500(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[recommendations.get_current_principal] = _machine_principal
    client = TestClient(app, raise_server_exceptions=False)

    monkeypatch.setattr(recommendations, "set_request_tool_context", AsyncMock())
    monkeypatch.setattr(
        recommendations,
        "generate_recommendations_for_account",
        AsyncMock(side_effect=RuntimeError("llm provider exploded")),
    )

    response = client.post("/api/v1/recommendations/generate", json={"account_id": "acct-123"})

    assert response.status_code == 500
    assert response.json() == {"detail": "Failed to generate recommendations."}
