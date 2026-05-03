from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.endpoints import llm
from app.middleware import auth0_middleware
from app.middleware.auth0_middleware import Auth0User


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
        token_scopes=["agentflow:admin"],
    )


async def _user_principal() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_123",
        email="user@example.com",
        tenant_name="tenant-a",
        name="Example User",
        principal_type="user",
        token_scopes=["llm:admin"],
    )


async def _non_admin_user_principal() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_456",
        email="member@example.com",
        tenant_name="tenant-a",
        name="Member User",
        principal_type="user",
        token_scopes=["read:stuff"],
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


def test_save_llm_configuration_allows_machine_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
    created_config = SimpleNamespace(
        uuid="cfg-created",
        provider="openai",
        key_source="tenant",
        model_preferences={},
        allowed_models=["openai/gpt-5.4-mini"],
        default_models={"chat": "openai/gpt-5.4-mini"},
        key_last_four="test",
        is_active=True,
    )
    tenant_service.save_tenant_key = AsyncMock(return_value=created_config)
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.post(
        "/llm/config",
        json={
            "provider": "openai",
            "api_key": "sk-test",
            "allowed_models": ["openai/gpt-5.4-mini"],
            "default_models": {"chat": "openai/gpt-5.4-mini"},
        },
    )

    assert response.status_code == 200
    tenant_service.save_tenant_key.assert_awaited_once_with(
        tenant_id="tenant-a",
        provider="openai",
        api_key="sk-test",
        user_id="service-user",
        model_preferences=None,
        allowed_models=["openai/gpt-5.4-mini"],
        default_models={"chat": "openai/gpt-5.4-mini"},
    )


def test_get_llm_configuration_allows_machine_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
    tenant_service.get_model_policy = AsyncMock(
        return_value=SimpleNamespace(mode="platform", allowed_models=frozenset(), default_models={})
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.get("/llm/config")

    assert response.status_code == 200
    assert response.json() == {
        "mode": "platform",
        "configurations": [],
        "allowed_models": [],
        "default_models": {},
    }


def test_delete_llm_configuration_allows_machine_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.delete_tenant_key = AsyncMock(return_value=True)
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.delete("/llm/config/config-123")

    assert response.status_code == 200
    assert response.json() == {"success": True}
    tenant_service.delete_tenant_key.assert_awaited_once_with(
        tenant_id="tenant-a",
        config_uuid="config-123",
        user_id="service-user",
    )


def test_save_llm_configuration_rejects_non_admin_user_principal():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _non_admin_user_principal
    client = TestClient(app)

    response = client.post(
        "/llm/config",
        json={
            "provider": "openai",
            "api_key": "sk-test",
        },
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "This endpoint requires a tenant admin principal."}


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
        allowed_models=["openai/gpt-5.4-mini"],
        default_models={"chat": "openai/gpt-5.4-mini"},
        key_last_four="test",
        is_active=True,
    )
    tenant_service.save_tenant_key = AsyncMock(return_value=created_config)
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.post(
        "/llm/config",
        json={
            "provider": "openai",
            "api_key": "sk-new",
            "model_preferences": {"chat": "balanced"},
            "allowed_models": ["openai/gpt-5.4-mini"],
            "default_models": {"chat": "openai/gpt-5.4-mini"},
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "uuid": "cfg-created",
        "provider": "openai",
        "has_custom_key": True,
        "model_preferences": {"chat": "balanced"},
        "allowed_models": ["openai/gpt-5.4-mini"],
        "default_models": {"chat": "openai/gpt-5.4-mini"},
        "key_last_four": "test",
        "is_active": True,
    }
    tenant_service.save_tenant_key.assert_awaited_once_with(
        tenant_id="tenant-a",
        provider="openai",
        api_key="sk-new",
        user_id="auth0|user_123",
        model_preferences={"chat": "balanced"},
        allowed_models=["openai/gpt-5.4-mini"],
        default_models={"chat": "openai/gpt-5.4-mini"},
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
        allowed_models=[],
        default_models={},
        key_last_four=None,
        is_active=True,
        updated_by_user_id=None,
    )
    tenant_service = AsyncMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[existing_config])
    tenant_service.save_tenant_key = AsyncMock()
    updated_config = SimpleNamespace(
        uuid="cfg-existing",
        provider="OPENAI",
        key_source="tenant",
        model_preferences={"chat": "new"},
        allowed_models=[],
        default_models={"tool": "openai/gpt-5.4-mini"},
        key_last_four=None,
        is_active=True,
    )
    tenant_service.update_model_preferences = AsyncMock(return_value=updated_config)
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.post(
        "/llm/config",
        json={
            "provider": "openai",
            "model_preferences": {"chat": "new"},
            "default_models": {"tool": "openai/gpt-5.4-mini"},
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "uuid": "cfg-existing",
        "provider": "openai",
        "has_custom_key": True,
        "model_preferences": {"chat": "new"},
        "allowed_models": [],
        "default_models": {"tool": "openai/gpt-5.4-mini"},
        "key_last_four": None,
        "is_active": True,
    }
    tenant_service.update_model_preferences.assert_awaited_once_with(
        tenant_id="tenant-a",
        provider="openai",
        model_preferences={"chat": "new"},
        user_id="auth0|user_123",
        allowed_models=None,
        default_models={"tool": "openai/gpt-5.4-mini"},
    )
    tenant_service.save_tenant_key.assert_not_called()


def test_set_llm_key_mode_for_admin_user(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.set_llm_key_mode = AsyncMock(return_value="platform")
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.put("/llm/config/mode", json={"mode": "platform"})

    assert response.status_code == 200
    assert response.json() == {"mode": "platform"}
    tenant_service.set_llm_key_mode.assert_awaited_once_with(
        "tenant-a",
        "platform",
        updated_by="auth0|user_123",
    )
