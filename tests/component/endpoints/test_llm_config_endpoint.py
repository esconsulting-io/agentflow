from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.endpoints import llm
from framework.middleware.auth0_middleware import Auth0User


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(llm.internal_router)
    app.include_router(llm.router)
    return app


async def _machine_principal() -> Auth0User:
    return Auth0User(
        auth0_user_id="service-user",
        email="service-user",
        tenant_name="tenant-a",
        name="syncly-api",
        principal_type="machine",
        auth0_client_id="syncly-api-client",
        token_subject="syncly-api-client@clients",
    )


async def _user_principal() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_123",
        email="user@example.com",
        tenant_name="tenant-a",
        name="Example User",
        principal_type="user",
    )


def test_resolve_llm_api_key_requires_authentication():
    client = TestClient(_build_test_app())

    response = client.get("/internal/llm/config/resolve-key/openai")

    assert response.status_code == 401
    assert response.json() == {"detail": "Authentication required"}


def test_resolve_llm_api_key_uses_principal_tenant_scope(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.get_api_key = AsyncMock(return_value="tenant-secret")
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.get("/internal/llm/config/resolve-key/openai")

    assert response.status_code == 200
    assert response.json() == {"api_key": "tenant-secret"}
    tenant_service.get_api_key.assert_awaited_once_with("tenant-a", "openai")


def test_resolve_llm_api_key_rejects_user_principal():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    response = client.get("/internal/llm/config/resolve-key/openai")

    assert response.status_code == 403
    assert response.json() == {"detail": "This endpoint requires a machine principal."}


def test_save_llm_configuration_rejects_machine_principal():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    response = client.post(
        "/api/llm/config",
        json={
            "provider": "openai",
            "api_key": "sk-test",
        },
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "This endpoint requires a user principal."}


def test_get_llm_configuration_rejects_machine_principal():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    response = client.get("/api/llm/config")

    assert response.status_code == 403
    assert response.json() == {"detail": "This endpoint requires a user principal."}


def test_delete_llm_configuration_rejects_machine_principal():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    response = client.delete("/api/llm/config/config-123")

    assert response.status_code == 403
    assert response.json() == {"detail": "This endpoint requires a user principal."}
