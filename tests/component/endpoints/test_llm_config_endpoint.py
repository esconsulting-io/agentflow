from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.endpoints import llm
from framework.middleware import auth0_middleware
from framework.middleware.auth0_middleware import Auth0User


class _SessionContextManager:
    def __init__(self, session: object) -> None:
        self._session = session

    async def __aenter__(self) -> object:
        return self._session

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _FakeDatabase:
    def __init__(self, session: object) -> None:
        self._session = session

    def async_session_factory(self) -> _SessionContextManager:
        return _SessionContextManager(self._session)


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


def test_resolve_llm_api_key_requires_authentication(monkeypatch):
    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", False)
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


def test_save_llm_configuration_creates_config_for_user_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
    created_config = SimpleNamespace(
        uuid="cfg-created",
        provider="openai",
        key_source="tenant",
        model_preferences={"chat": "balanced"},
        is_active=True,
    )
    tenant_service.save_tenant_key = AsyncMock(return_value=created_config)
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.post(
        "/api/llm/config",
        json={
            "provider": "openai",
            "api_key": "sk-new",
            "model_preferences": {"chat": "balanced"},
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "uuid": "cfg-created",
        "provider": "openai",
        "has_custom_key": True,
        "model_preferences": {"chat": "balanced"},
        "is_active": True,
    }
    tenant_service.save_tenant_key.assert_awaited_once_with(
        tenant_id="tenant-a",
        provider="openai",
        api_key="sk-new",
        user_id="auth0|user_123",
        model_preferences={"chat": "balanced"},
    )


def test_save_llm_configuration_updates_existing_config_case_insensitive_provider(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    existing_config = SimpleNamespace(
        uuid="cfg-existing",
        provider="OPENAI",
        key_source="tenant",
        model_preferences={"chat": "old"},
        is_active=True,
        updated_by_user_id=None,
    )
    tenant_service = AsyncMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[existing_config])
    tenant_service.save_tenant_key = AsyncMock()
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    session = AsyncMock()

    async def fake_get_database() -> _FakeDatabase:
        return _FakeDatabase(session)

    monkeypatch.setattr(llm, "get_database", fake_get_database)

    response = client.post(
        "/api/llm/config",
        json={
            "provider": "openai",
            "model_preferences": {"chat": "new"},
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "uuid": "cfg-existing",
        "provider": "OPENAI",
        "has_custom_key": True,
        "model_preferences": {"chat": "new"},
        "is_active": True,
    }
    assert existing_config.model_preferences == {"chat": "new"}
    assert existing_config.updated_by_user_id == "auth0|user_123"
    session.commit.assert_awaited_once()
    session.refresh.assert_awaited_once_with(existing_config)
    tenant_service.save_tenant_key.assert_not_called()
