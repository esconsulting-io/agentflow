from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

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
        token_scopes=["agentflow:admin", "agentflow:llm-key:resolve"],
    )


async def _user_principal() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_123",
        email="user@example.com",
        tenant_name="tenant-a",
        name="Example User",
        principal_type="user",
        token_scopes=["llm:admin"],
        raw_token="user-token",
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


def _allow_user_admin(monkeypatch):
    monkeypatch.setattr(
        "app.endpoints.principal_guards.get_user_permission_type",
        AsyncMock(return_value="admin"),
    )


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


def test_resolve_llm_api_key_supports_external_providers(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    external_service = AsyncMock()
    external_service.resolve_api_key = AsyncMock(return_value="tenant-pplx")
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(llm, "get_tenant_external_api_key_service", lambda: external_service)

    response = client.get("/internal/llm/config/resolve-key/perplexity")

    assert response.status_code == 200
    assert response.json() == {"api_key": "tenant-pplx"}
    external_service.resolve_api_key.assert_awaited_once_with("tenant-a", "perplexity")
    tenant_service.get_api_key.assert_not_called()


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
        encrypted_api_key="encrypted-openai",
        model_preferences={},
        allowed_models=["openai/gpt-5.4-mini"],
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
    )


def test_get_llm_configuration_allows_machine_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
    tenant_service.get_model_policy = AsyncMock(
        return_value=SimpleNamespace(mode="platform", allowed_models=frozenset())
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.get("/llm/config")

    assert response.status_code == 200
    expected_provider_options = [option.model_dump() for option in llm._api_key_provider_options()]
    assert response.json() == {
        "mode": "platform",
        "configurations": [],
        "allowed_models": [],
        "provider_options": expected_provider_options,
    }


def test_configuration_response_does_not_claim_missing_tenant_key():
    config = SimpleNamespace(
        uuid="cfg-corrupt",
        provider="openai",
        key_source="tenant",
        encrypted_api_key=None,
        model_preferences={},
        allowed_models=["openai/gpt-5.4-mini"],
        key_last_four=None,
        is_active=True,
    )

    assert llm._configuration_response(config).has_custom_key is False


def test_byo_model_category_distinguishes_provider_locked_models():
    assert llm.byo_model_category("openai/gpt-5.4-mini") == "chat"
    assert llm.byo_model_category("openai/text-embedding-3-small") == "embedding"
    assert llm.byo_model_category("cohere/rerank-english-v3.0") == "rerank"


def test_delete_llm_configuration_allows_machine_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.delete_tenant_key = AsyncMock(return_value=True)
    external_service = MagicMock()
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(llm, "get_tenant_external_api_key_service", lambda: external_service)

    response = client.delete("/llm/config/config-123")

    assert response.status_code == 200
    assert response.json() == {"success": True}
    tenant_service.delete_tenant_key.assert_awaited_once_with(
        tenant_id="tenant-a",
        config_uuid="config-123",
        user_id="service-user",
    )
    external_service.invalidate_tenant_cache.assert_called_once_with("tenant-a")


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


def test_save_llm_configuration_rejects_default_models(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    response = client.post(
        "/llm/config",
        json={
            "provider": "openai",
            "api_key": "sk-test",
            "allowed_models": ["openai/gpt-5.4-mini"],
            "default_models": {"chat": "openai/gpt-5.4-mini"},
        },
    )

    assert response.status_code == 422


def test_save_llm_configuration_creates_config_for_user_principal(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
    created_config = SimpleNamespace(
        uuid="cfg-created",
        provider="openai",
        key_source="tenant",
        encrypted_api_key="encrypted-openai",
        model_preferences={"chat": "balanced"},
        allowed_models=["openai/gpt-5.4-mini"],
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
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "uuid": "cfg-created",
        "provider": "openai",
        "provider_type": "llm",
        "has_custom_key": True,
        "model_preferences": {"chat": "balanced"},
        "allowed_models": ["openai/gpt-5.4-mini"],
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
    )


def test_save_llm_configuration_updates_existing_config_case_insensitive_provider(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    existing_config = SimpleNamespace(
        uuid="cfg-existing",
        provider="OPENAI",
        key_source="tenant",
        encrypted_api_key="encrypted-openai",
        model_preferences={"chat": "old"},
        allowed_models=[],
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
        encrypted_api_key="encrypted-openai",
        model_preferences={"chat": "new"},
        allowed_models=["openai/gpt-5.4-mini"],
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
            "allowed_models": ["openai/gpt-5.4-mini"],
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "uuid": "cfg-existing",
        "provider": "openai",
        "provider_type": "llm",
        "has_custom_key": True,
        "model_preferences": {"chat": "new"},
        "allowed_models": ["openai/gpt-5.4-mini"],
        "key_last_four": None,
        "is_active": True,
    }
    tenant_service.update_model_preferences.assert_awaited_once_with(
        tenant_id="tenant-a",
        provider="openai",
        model_preferences={"chat": "new"},
        user_id="auth0|user_123",
        allowed_models=["openai/gpt-5.4-mini"],
    )
    tenant_service.save_tenant_key.assert_not_called()


def test_save_llm_configuration_creates_external_api_key_config(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    external_service = AsyncMock()
    created_config = SimpleNamespace(
        uuid="cfg-perplexity",
        provider="perplexity",
        key_source="tenant",
        encrypted_api_key="encrypted-perplexity",
        model_preferences=None,
        allowed_models=[],
        key_last_four="pplx",
        is_active=True,
    )
    external_service.save_tenant_key = AsyncMock(return_value=created_config)
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(llm, "get_tenant_external_api_key_service", lambda: external_service)

    response = client.post(
        "/llm/config",
        json={
            "provider": "perplexity",
            "api_key": "tenant-pplx",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "uuid": "cfg-perplexity",
        "provider": "perplexity",
        "provider_type": "external",
        "has_custom_key": True,
        "model_preferences": None,
        "allowed_models": [],
        "key_last_four": "pplx",
        "is_active": True,
    }
    external_service.save_tenant_key.assert_awaited_once_with(
        tenant_id="tenant-a",
        provider="perplexity",
        api_key="tenant-pplx",
        user_id="auth0|user_123",
    )
    tenant_service.get_tenant_configurations.assert_not_called()


def test_save_external_api_key_rejects_model_preferences(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: AsyncMock())
    monkeypatch.setattr(llm, "get_tenant_external_api_key_service", lambda: AsyncMock())

    response = client.post(
        "/llm/config",
        json={
            "provider": "theirstack",
            "api_key": "tenant-jobs",
            "model_preferences": {"chat": "balanced"},
        },
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "Model preferences can only be configured for LLM providers."}


def test_set_llm_key_mode_for_admin_user(monkeypatch):
    _allow_user_admin(monkeypatch)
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


def test_set_llm_key_mode_returns_validation_error(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.set_llm_key_mode = AsyncMock(side_effect=ValueError("Save at least one tenant LLM provider key."))
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.put("/llm/config/mode", json={"mode": "byo"})

    assert response.status_code == 400
    assert response.json() == {"detail": "Save at least one tenant LLM provider key."}


def test_delete_llm_configuration_returns_validation_error(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.delete_tenant_key = AsyncMock(
        side_effect=ValueError("BYO mode requires at least one OpenAI embedding model.")
    )
    external_service = MagicMock()
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(llm, "get_tenant_external_api_key_service", lambda: external_service)

    response = client.delete("/llm/config/config-123")

    assert response.status_code == 400
    assert response.json() == {"detail": "BYO mode requires at least one OpenAI embedding model."}
    external_service.invalidate_tenant_cache.assert_not_called()


def test_test_api_key_uses_current_grok_default_for_xai(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    captured = {}

    async def fake_completion(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(llm.litellm, "acompletion", fake_completion)
    monkeypatch.setattr(llm, "install_shared_http_client", lambda _: None)

    response = client.post(
        "/llm/config/test-key",
        json={"provider": "xai", "api_key": "xai-test"},
    )

    assert response.status_code == 200
    assert response.json() == {"valid": True, "error": None, "tested_models": ["xai/grok-4.3"]}
    assert captured["model"] == "xai/grok-4.3"
    assert captured["api_key"] == "xai-test"


def test_model_options_include_cost_metadata_without_routing_defaults(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    response = client.get("/llm/config/model-options")

    assert response.status_code == 200
    body = response.json()
    gpt_model = next(model for model in body["models"] if model["id"] == "openai/gpt-5.4")
    assert gpt_model["cost_per_1k_tokens"]["input"] > 0
    assert gpt_model["context_window"] > 0
    assert "use_cases" not in body
    assert "use_case_options" not in body


def test_test_api_key_validates_requested_chat_and_embedding_models(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    completions = []
    embeddings = []

    async def fake_completion(**kwargs):
        completions.append(kwargs)
        return SimpleNamespace()

    async def fake_embedding(**kwargs):
        embeddings.append(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(llm.litellm, "acompletion", fake_completion)
    monkeypatch.setattr(llm.litellm, "aembedding", fake_embedding)
    monkeypatch.setattr(llm, "install_shared_http_client", lambda _: None)

    response = client.post(
        "/llm/config/test-key",
        json={
            "provider": "openai",
            "api_key": "sk-test",
            "models": ["openai/gpt-5.4-mini", "openai/text-embedding-3-small"],
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "valid": True,
        "error": None,
        "tested_models": ["openai/gpt-5.4-mini", "openai/text-embedding-3-small"],
    }
    assert [call["model"] for call in completions] == ["openai/gpt-5.4-mini"]
    assert [call["model"] for call in embeddings] == ["openai/text-embedding-3-small"]
    assert completions[0]["api_key"] == "sk-test"
    assert embeddings[0]["api_key"] == "sk-test"


def test_test_api_key_limits_requested_model_count(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    completion = AsyncMock()
    embedding = AsyncMock()
    monkeypatch.setattr(llm.litellm, "acompletion", completion)
    monkeypatch.setattr(llm.litellm, "aembedding", embedding)
    monkeypatch.setattr(llm, "install_shared_http_client", lambda _: None)

    response = client.post(
        "/llm/config/test-key",
        json={
            "provider": "openai",
            "api_key": "sk-test",
            "models": [
                "openai/gpt-5.4",
                "openai/gpt-5.4-mini",
                "openai/text-embedding-3-small",
            ],
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "valid": False,
        "error": "Test at most 2 models per API key check.",
    }
    completion.assert_not_awaited()
    embedding.assert_not_awaited()


def test_test_api_key_rejects_model_outside_provider(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    monkeypatch.setattr(llm, "install_shared_http_client", lambda _: None)

    response = client.post(
        "/llm/config/test-key",
        json={
            "provider": "openai",
            "api_key": "sk-test",
            "models": ["anthropic/claude-haiku-4-5-20251001"],
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "valid": False,
        "error": "Model 'anthropic/claude-haiku-4-5-20251001' is not supported for provider 'openai'.",
    }


def test_test_api_key_rejects_legacy_singular_model_field(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    response = client.post(
        "/llm/config/test-key",
        json={
            "provider": "openai",
            "api_key": "sk-test",
            "model": "openai/gpt-5.4-mini",
        },
    )

    assert response.status_code == 422


def test_test_api_key_rejects_blank_requested_model(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    response = client.post(
        "/llm/config/test-key",
        json={
            "provider": "openai",
            "api_key": "sk-test",
            "models": [""],
        },
    )

    assert response.status_code == 200
    assert response.json() == {"valid": False, "error": "Model id cannot be empty."}


def test_test_api_key_rejects_duplicate_requested_model(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    response = client.post(
        "/llm/config/test-key",
        json={
            "provider": "openai",
            "api_key": "sk-test",
            "models": ["openai/gpt-5.4-mini", "openai/gpt-5.4-mini"],
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "valid": False,
        "error": "Duplicate model id: 'openai/gpt-5.4-mini'.",
    }


def test_test_api_key_rejects_blank_api_key(monkeypatch):
    _allow_user_admin(monkeypatch)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    completion = AsyncMock()
    monkeypatch.setattr(llm.litellm, "acompletion", completion)

    response = client.post(
        "/llm/config/test-key",
        json={"provider": "openai", "api_key": "  "},
    )

    assert response.status_code == 200
    assert response.json() == {"valid": False, "error": "API key cannot be empty."}
    completion.assert_not_awaited()
