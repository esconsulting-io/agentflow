from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import llm
from app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE
from app.middleware import auth0_middleware
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.billing.provider_rate_cards import ProviderRateEntry
from framework.budget.providers import tenant_budget_context
from framework.identity.principal import PrincipalRef
from framework.llm.helper_models import default_agentflow_helper_models
from framework.llm.model_registry import (
    ModelSpec,
    clear_spec_overrides,
    get_model_category,
    get_supported_model_ids,
    set_catalog_model_specs,
    set_model_catalog_ready,
    sort_model_ids_for_display,
)
from framework.llm.provider_model_access import is_provider_model_access_probe_supported
from framework.services.bedrock_llm import BEDROCK_DISCOVERED_MODEL_IDS_KEY, BedrockDiscoveredModel
from framework.services.tenant_llm_service import ResolvedModelPricing
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

_MACHINE_USER_ID = PrincipalRef(
    provider="auth0",
    issuer="https://tenant.auth0.test",
    subject="syncly-api-client@clients",
    kind="service",
).user_id
_HELPER_MODELS = default_agentflow_helper_models()


@pytest.fixture(autouse=True)
def _stub_provider_model_access(monkeypatch):
    async def resolve_access(*, model_ids, **_kwargs):
        return {
            model_id: llm.ProviderModelAccess(
                accessible=True if is_provider_model_access_probe_supported(model_id) else None,
                reason=None,
            )
            for model_id in model_ids
        }

    monkeypatch.setattr(llm, "resolve_provider_model_access", resolve_access)


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(llm.internal_router)
    app.include_router(llm.router)
    return app


def _allow_all_scoped_pricing(tenant_service: MagicMock) -> None:
    async def availability(_tenant_id, model_ids, *, credential_mode):
        del credential_mode
        return dict.fromkeys(model_ids, True)

    async def details(_tenant_id, model_ids, *, credential_mode):
        del credential_mode
        return {model_id: ResolvedModelPricing(priceable=True) for model_id in model_ids}

    tenant_service.resolve_model_pricing_availability = AsyncMock(side_effect=availability)
    tenant_service.resolve_model_pricing_details = AsyncMock(side_effect=details)


def _allow_scoped_pricing_except(tenant_service: MagicMock, unavailable_model_ids: set[str]) -> None:
    async def availability(_tenant_id, model_ids, *, credential_mode):
        del credential_mode
        return {model_id: model_id not in unavailable_model_ids for model_id in model_ids}

    async def details(_tenant_id, model_ids, *, credential_mode):
        del credential_mode
        return {
            model_id: ResolvedModelPricing(priceable=model_id not in unavailable_model_ids) for model_id in model_ids
        }

    tenant_service.resolve_model_pricing_availability = AsyncMock(side_effect=availability)
    tenant_service.resolve_model_pricing_details = AsyncMock(side_effect=details)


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
        tenant_name="tenant-a",
        name="syncly-api",
        auth0_client_id="syncly-api-client",
        token_scopes=["agentflow:admin", "agentflow:llm-key:resolve"],
        runtime_budget_context=tenant_budget_context("tenant-a"),
    )


async def _machine_generation_config_principal() -> AuthenticatedPrincipal:
    principal = await _machine_principal()
    return principal.model_copy(update={"token_scopes": [*principal.token_scopes, MACHINE_AGENT_CHAT_SCOPE]})


async def _user_principal() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="tenant-a",
        name="Example User",
        principal_type="user",
        token_scopes=["agentflow:admin"],
        raw_token="user-token",
        runtime_budget_context=tenant_budget_context("tenant-a"),
    )


async def _non_admin_user_principal() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_456"),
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


def test_validate_generation_configs_uses_canonical_model_registry():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_generation_config_principal
    client = TestClient(app)

    response = client.post(
        "/internal/llm/config/validate",
        json={"configs": [{"model": "openai/gpt-5.4-mini", "temperature": 1.0}]},
    )

    assert response.status_code == 200
    assert response.json() == {"valid": True, "errors": []}


def test_validate_generation_configs_reports_model_capability_errors():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_generation_config_principal
    client = TestClient(app)

    response = client.post(
        "/internal/llm/config/validate",
        json={"configs": [{"model": "openai/gpt-5.4-mini", "temperature": 0.2}]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is False
    assert body["errors"]
    assert body["errors"][0]["index"] == 0
    assert body["errors"][0]["path"] == "config"


def test_validate_generation_configs_rejects_unsupported_reasoning_controls():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_generation_config_principal
    client = TestClient(app)

    response = client.post(
        "/internal/llm/config/validate",
        json={"configs": [{"model": "openrouter/openai/gpt-5.4-mini", "reasoning_effort": "low"}]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is False
    assert body["errors"][0]["index"] == 0
    assert body["errors"][0]["path"] == "config"
    assert "cannot prove support" in body["errors"][0]["message"]


def test_validate_generation_configs_requires_machine_scope():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    response = client.post(
        "/internal/llm/config/validate",
        json={"configs": [{"model": "openai/gpt-5.4-mini"}]},
    )

    assert response.status_code == 403
    assert response.json() == {"detail": f"Machine token is missing required scope: {MACHINE_AGENT_CHAT_SCOPE}"}


def test_validate_generation_configs_preserves_batch_error_indices_and_rejects_unknown_controls():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_generation_config_principal
    client = TestClient(app)

    response = client.post(
        "/internal/llm/config/validate",
        json={
            "configs": [
                {"model": "openai/gpt-5.4-mini", "temperature": 1.0},
                {"model": "openai/gpt-5.4-mini", "temperature": 0.2},
                {"model": "openai/gpt-5.4-mini", "unknown_control": True},
            ]
        },
    )

    assert response.status_code == 200
    assert response.json()["valid"] is False
    assert [(error["index"], error["path"]) for error in response.json()["errors"]] == [
        (1, "config"),
        (2, "config"),
    ]
    assert "unknown_control" in response.json()["errors"][1]["message"]


@pytest.mark.parametrize("count", [0, 101])
def test_validate_generation_configs_enforces_batch_bounds(count: int):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_generation_config_principal
    response = TestClient(app).post("/internal/llm/config/validate", json={"configs": [{}] * count})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "configs"]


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
        pricing_authorization="standard_list",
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
            "pricing_authorization": "standard_list",
        },
    )

    assert response.status_code == 200
    tenant_service.save_tenant_key.assert_awaited_once_with(
        tenant_id="tenant-a",
        provider="openai",
        api_key="sk-test",
        user_id=_MACHINE_USER_ID,
        model_preferences=None,
        allowed_models=["openai/gpt-5.4-mini"],
        pricing_authorization="standard_list",
    )


def test_get_llm_configuration_allows_machine_principal(monkeypatch):
    clear_spec_overrides()
    # Clearing the overlay closes the catalog gate; this test asserts on the
    # code registry's catalog, so it opts back in explicitly.
    set_model_catalog_ready(True)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    _allow_all_scoped_pricing(tenant_service)
    tenant_service.get_model_configuration_snapshot = AsyncMock(
        return_value=(
            [],
            SimpleNamespace(
                mode="platform",
                allowed_models=frozenset(),
                default_reflection_model=None,
                enabled_models=frozenset({"openai/gpt-5.4-mini"}),
                enabled_embedding_models=frozenset(llm.SUPPORTED_EMBEDDING_MODEL_IDS),
                disabled_providers=frozenset(),
                disabled_models=frozenset(),
                is_model_enabled=lambda model_id: model_id == "openai/gpt-5.4-mini",
            ),
            _HELPER_MODELS,
        )
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(
        llm,
        "resolve_provider_model_access",
        AsyncMock(
            side_effect=lambda **kwargs: {
                model_id: llm.ProviderModelAccess(accessible=True) for model_id in kwargs["model_ids"]
            }
        ),
    )

    response = client.get("/llm/config")

    assert response.status_code == 200
    expected_provider_options = [option.model_dump() for option in llm._api_key_provider_options()]
    assert response.json() == {
        "mode": "platform",
        "configurations": [],
        "allowed_models": [],
        "enabled_models": ["openai/gpt-5.4-mini"],
        "available_chat_models": ["openai/gpt-5.4-mini"],
        "enabled_embedding_models": llm.sort_model_ids_for_display(llm.SUPPORTED_EMBEDDING_MODEL_IDS),
        "helper_models": _HELPER_MODELS,
        "default_reflection_model": None,
        "resolved_reflection_model": "openai/gpt-5.4-mini",
        "disabled_providers": [],
        "provider_options": expected_provider_options,
    }
    # External providers are surfaced via /api/v1/integrations now, never here.
    returned_providers = {option["provider"] for option in response.json()["provider_options"]}
    assert all(option["provider_type"] == "llm" for option in response.json()["provider_options"])
    assert "perplexity" not in returned_providers
    assert "reddit" not in returned_providers
    assert "theirstack" not in returned_providers


def test_get_llm_configuration_excludes_provider_denied_model_from_executable_set(monkeypatch):
    clear_spec_overrides()
    set_model_catalog_ready(True)
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)
    model_id = "openai/gpt-5.4-mini"
    tenant_service = AsyncMock()
    _allow_all_scoped_pricing(tenant_service)
    tenant_service.get_model_configuration_snapshot = AsyncMock(
        return_value=(
            [],
            SimpleNamespace(
                mode="platform",
                allowed_models=frozenset(),
                default_reflection_model=None,
                enabled_models=frozenset({model_id}),
                enabled_embedding_models=frozenset(llm.SUPPORTED_EMBEDDING_MODEL_IDS),
                disabled_providers=frozenset(),
                disabled_models=frozenset(),
                is_model_enabled=lambda candidate: candidate == model_id,
            ),
            _HELPER_MODELS,
        )
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(
        llm,
        "resolve_provider_model_access",
        AsyncMock(
            side_effect=lambda **kwargs: {
                candidate: llm.ProviderModelAccess(
                    accessible=False,
                    reason="The resolved provider credentials do not include this model.",
                )
                for candidate in kwargs["model_ids"]
            }
        ),
    )

    response = client.get("/llm/config")

    assert response.status_code == 200
    assert response.json()["enabled_models"] == [model_id]
    assert response.json()["available_chat_models"] == []


def test_rotated_byo_scope_keeps_retained_model_visible_but_not_invocable_without_a_card(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    model_id = "openai/gpt-5.4-mini"
    config = SimpleNamespace(
        uuid="cfg-rotated",
        provider="openai",
        key_source="tenant",
        encrypted_api_key="encrypted-openai",
        model_preferences=None,
        allowed_models=[model_id],
        key_last_four="ated",
        pricing_authorization="standard_list",
        is_active=True,
    )
    tenant_service = AsyncMock()
    tenant_service.resolve_model_pricing_details = AsyncMock(
        return_value={model_id: ResolvedModelPricing(priceable=False)}
    )
    tenant_service.get_model_configuration_snapshot = AsyncMock(
        return_value=(
            [config],
            SimpleNamespace(
                mode="byo",
                allowed_models=frozenset({model_id}),
                default_reflection_model=None,
                enabled_models=frozenset({model_id}),
                enabled_embedding_models=frozenset(),
                disabled_providers=frozenset(),
                disabled_models=frozenset(),
                is_model_enabled=lambda candidate: candidate == model_id,
            ),
            dict.fromkeys(_HELPER_MODELS),
        )
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.get("/llm/config")

    assert response.status_code == 200
    body = response.json()
    assert body["allowed_models"] == [model_id]
    assert body["enabled_models"] == [model_id]
    assert body["available_chat_models"] == []
    assert body["configurations"][0]["allowed_models"] == [model_id]
    assert body["configurations"][0]["pricing_authorization"] == "standard_list"
    assert body["configurations"][0]["billing_scope_id"] == llm.byo_billing_scope_id(
        tenant_id="tenant-a",
        configuration_id="cfg-rotated",
        provider="openai",
    )


def test_get_llm_configuration_keeps_static_helpers_and_hides_unknown_models(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)
    static_model = "anthropic/claude-sonnet-4-20250514"
    current_model = "openai/gpt-5.4-mini"
    removed_model = "openai/model-removed-from-catalog"
    helper_models = dict.fromkeys(_HELPER_MODELS, static_model)
    tenant_service = AsyncMock()
    _allow_all_scoped_pricing(tenant_service)
    tenant_service.get_model_configuration_snapshot = AsyncMock(
        return_value=(
            [],
            SimpleNamespace(
                mode="platform",
                allowed_models=frozenset(),
                default_reflection_model=static_model,
                enabled_models=frozenset({current_model, static_model, removed_model}),
                enabled_embedding_models=frozenset(llm.SUPPORTED_EMBEDDING_MODEL_IDS),
                disabled_providers=frozenset(),
                disabled_models=frozenset(),
                is_model_enabled=lambda model_id: model_id in {current_model, static_model, removed_model},
            ),
            helper_models,
        )
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(
        llm,
        "resolve_provider_model_access",
        AsyncMock(
            side_effect=lambda **kwargs: {
                model_id: llm.ProviderModelAccess(accessible=True) for model_id in kwargs["model_ids"]
            }
        ),
    )
    set_catalog_model_specs(
        overrides={},
        discovered={},
        available_model_ids={current_model},
        snapshot_id="catalog:test",
    )
    response = client.get("/llm/config")

    assert response.status_code == 200
    body = response.json()
    assert body["enabled_models"] == llm.sort_model_ids_for_display({current_model, static_model, removed_model})
    assert body["available_chat_models"] == llm.sort_model_ids_for_display({current_model, static_model})
    assert set(body["helper_models"].values()) == {static_model}
    assert body["default_reflection_model"] == static_model
    assert body["resolved_reflection_model"] == static_model


def test_configuration_response_does_not_claim_missing_tenant_key():
    config = SimpleNamespace(
        uuid="cfg-corrupt",
        provider="openai",
        key_source="tenant",
        encrypted_api_key=None,
        model_preferences={},
        allowed_models=["openai/gpt-5.4-mini"],
        key_last_four=None,
        pricing_authorization="standard_list",
        is_active=True,
    )

    assert llm._configuration_response(config, tenant_id="tenant-a").has_custom_key is False


def test_configuration_response_preserves_models_missing_from_live_catalog():
    current_model = "openai/gpt-5.4-mini"
    sunset_model = "anthropic/claude-sonnet-4-20250514"
    config = SimpleNamespace(
        uuid="cfg-live-filter",
        provider="openai",
        key_source="tenant",
        encrypted_api_key="encrypted-openai",
        model_preferences={},
        allowed_models=[current_model, sunset_model],
        key_last_four="test",
        pricing_authorization="standard_list",
        is_active=True,
    )
    set_catalog_model_specs(
        overrides={},
        discovered={},
        available_model_ids={current_model},
        snapshot_id="catalog:test",
    )
    response = llm._configuration_response(config, tenant_id="tenant-a")

    assert response.allowed_models == [current_model, sunset_model]


def test_configuration_response_preserves_bedrock_models_missing_from_discovery():
    sunset_model = "bedrock/us.anthropic.claude-sonnet-4-v1:0"
    config = SimpleNamespace(
        uuid="cfg-bedrock-retained",
        provider="bedrock",
        key_source="tenant",
        encrypted_api_key="encrypted-bedrock",
        model_preferences={"bedrock_discovered_models": []},
        allowed_models=[sunset_model],
        key_last_four="test",
        pricing_authorization="standard_list",
        is_active=True,
    )

    assert llm._configuration_response(config, tenant_id="tenant-a").allowed_models == [sunset_model]


def test_byo_model_category_distinguishes_provider_locked_models():
    assert llm.get_model_category("openai/gpt-5.4-mini") == "chat"
    assert llm.get_model_category("openai/text-embedding-3-small") == "embedding"
    assert llm.get_model_category("bedrock/amazon.titan-embed-text-v2:0") == "embedding"
    assert llm.get_model_category("openrouter/openai/text-embedding-3-small") == "embedding"
    assert llm.get_model_category("cohere/rerank-english-v3.0") == "rerank"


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
        user_id=_MACHINE_USER_ID,
    )
    # Decoupling: deleting an LLM config no longer touches the external
    # integrations cache (external credentials live in tenant_integrations now).
    external_service.invalidate_tenant_cache.assert_not_called()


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
        pricing_authorization="standard_list",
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
            "pricing_authorization": "standard_list",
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
        "billing_scope_id": llm.byo_billing_scope_id(
            tenant_id="tenant-a",
            configuration_id="cfg-created",
            provider="openai",
        ),
        "pricing_authorization": "standard_list",
        "is_active": True,
    }
    tenant_service.save_tenant_key.assert_awaited_once_with(
        tenant_id="tenant-a",
        provider="openai",
        api_key="sk-new",
        user_id=canonical_test_user_id("auth0|user_123"),
        model_preferences={"chat": "balanced"},
        allowed_models=["openai/gpt-5.4-mini"],
        pricing_authorization="standard_list",
    )


def test_save_llm_configuration_creates_bedrock_api_key_config(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
    created_config = SimpleNamespace(
        uuid="cfg-bedrock",
        provider="bedrock",
        key_source="tenant",
        encrypted_api_key="encrypted-bedrock",
        model_preferences={
            llm.BEDROCK_AUTH_MODE_KEY: "api_key",
            llm.BEDROCK_REGION_KEY: "us-east-1",
            BEDROCK_DISCOVERED_MODEL_IDS_KEY: ["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"],
        },
        allowed_models=["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"],
        key_last_four="test",
        pricing_authorization="standard_list",
        is_active=True,
    )
    tenant_service.save_bedrock_credentials = AsyncMock(return_value=created_config)
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.post(
        "/llm/config",
        json={
            "provider": "bedrock",
            "auth_mode": "api_key",
            "aws_region": "us-east-1",
            "api_key": "bedrock-test",
            "allowed_models": ["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"],
            "pricing_authorization": "standard_list",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "uuid": "cfg-bedrock",
        "provider": "bedrock",
        "provider_type": "llm",
        "has_custom_key": True,
        "model_preferences": {
            llm.BEDROCK_AUTH_MODE_KEY: "api_key",
            llm.BEDROCK_REGION_KEY: "us-east-1",
            BEDROCK_DISCOVERED_MODEL_IDS_KEY: ["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"],
        },
        "allowed_models": ["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"],
        "key_last_four": "test",
        "billing_scope_id": llm.byo_billing_scope_id(
            tenant_id="tenant-a",
            configuration_id="cfg-bedrock",
            provider="bedrock",
        ),
        "pricing_authorization": "standard_list",
        "auth_mode": "api_key",
        "aws_region": "us-east-1",
        "is_active": True,
    }
    tenant_service.save_bedrock_credentials.assert_awaited_once_with(
        tenant_id="tenant-a",
        auth_mode="api_key",
        aws_region="us-east-1",
        api_key="bedrock-test",
        aws_access_key_id=None,
        aws_secret_access_key=None,
        aws_session_token=None,
        user_id=canonical_test_user_id("auth0|user_123"),
        model_preferences=None,
        allowed_models=["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"],
        pricing_authorization="standard_list",
    )


def test_save_llm_configuration_rejects_bedrock_region_update_without_credentials(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.get_tenant_configurations = AsyncMock(
        return_value=[
            SimpleNamespace(
                uuid="cfg-bedrock",
                provider="bedrock",
                key_source="tenant",
                encrypted_api_key="encrypted-bedrock",
                allowed_models=["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"],
                model_preferences={
                    llm.BEDROCK_AUTH_MODE_KEY: "api_key",
                    llm.BEDROCK_REGION_KEY: "us-east-1",
                },
                key_last_four="test",
                is_active=True,
            )
        ]
    )
    tenant_service.save_bedrock_credentials = AsyncMock(side_effect=ValueError("Bedrock api_key is required."))
    tenant_service.update_model_preferences = AsyncMock()
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.post(
        "/llm/config",
        json={
            "provider": "bedrock",
            "aws_region": "us-west-2",
            "allowed_models": ["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"],
        },
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "Bedrock api_key is required."}
    tenant_service.save_bedrock_credentials.assert_awaited_once()
    tenant_service.update_model_preferences.assert_not_awaited()


def test_save_llm_configuration_updates_existing_config_case_insensitive_provider(monkeypatch):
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
        pricing_authorization="standard_list",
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
        pricing_authorization="standard_list",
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
        "billing_scope_id": llm.byo_billing_scope_id(
            tenant_id="tenant-a",
            configuration_id="cfg-existing",
            provider="openai",
        ),
        "pricing_authorization": "standard_list",
        "is_active": True,
    }
    tenant_service.update_model_preferences.assert_awaited_once_with(
        tenant_id="tenant-a",
        provider="openai",
        model_preferences={"chat": "new"},
        user_id=canonical_test_user_id("auth0|user_123"),
        allowed_models=["openai/gpt-5.4-mini"],
    )
    tenant_service.save_tenant_key.assert_not_called()


def test_save_llm_configuration_rejects_external_provider(monkeypatch):
    # External providers are decoupled: they are now configured via
    # /api/v1/integrations and must be rejected on the LLM-config endpoint.
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    external_service = AsyncMock()
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(llm, "get_tenant_external_api_key_service", lambda: external_service)

    response = client.post(
        "/llm/config",
        json={
            "provider": "perplexity",
            "api_key": "tenant-pplx",
        },
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "External providers are configured via /api/v1/integrations"}
    tenant_service.get_tenant_configurations.assert_not_called()
    external_service.save_tenant_key.assert_not_called()


def test_save_llm_configuration_rejects_external_provider_before_model_preferences(monkeypatch):
    # Even with model_preferences present, an external provider is rejected with
    # the integrations-decoupling error (external providers never reach the
    # LLM-provider model-preference path).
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
    assert response.json() == {"detail": "External providers are configured via /api/v1/integrations"}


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
        updated_by=canonical_test_user_id("auth0|user_123"),
    )


def test_set_llm_key_mode_returns_validation_error(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.set_llm_key_mode = AsyncMock(side_effect=ValueError("Save at least one tenant LLM provider key."))
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.put("/llm/config/mode", json={"mode": "byo"})

    assert response.status_code == 400
    assert response.json() == {"detail": "Save at least one tenant LLM provider key."}


def test_set_llm_model_availability_for_admin_user(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    _allow_all_scoped_pricing(tenant_service)
    tenant_service.set_model_availability = AsyncMock()
    tenant_service.get_model_configuration_snapshot = AsyncMock(
        return_value=(
            [],
            SimpleNamespace(
                mode="platform",
                allowed_models=frozenset(),
                default_reflection_model=None,
                enabled_models=frozenset({"anthropic/claude-haiku-4-5-20251001"}),
                enabled_embedding_models=frozenset(llm.SUPPORTED_EMBEDDING_MODEL_IDS),
                disabled_providers=frozenset({"xai"}),
                disabled_models=frozenset(),
                is_model_enabled=lambda model_id: model_id == "anthropic/claude-haiku-4-5-20251001",
            ),
            _HELPER_MODELS,
        )
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.put(
        "/llm/config/availability",
        json={
            "disabled_providers": ["xai"],
            "enabled_models": ["anthropic/claude-haiku-4-5-20251001"],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["disabled_providers"] == ["xai"]
    assert body["enabled_models"] == ["anthropic/claude-haiku-4-5-20251001"]
    tenant_service.set_model_availability.assert_awaited_once_with(
        "tenant-a",
        disabled_providers=["xai"],
        enabled_models=["anthropic/claude-haiku-4-5-20251001"],
        updated_by=_MACHINE_USER_ID,
    )


def test_set_llm_model_availability_accepts_openrouter_provider(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    _allow_all_scoped_pricing(tenant_service)
    tenant_service.set_model_availability = AsyncMock()
    tenant_service.get_model_configuration_snapshot = AsyncMock(
        return_value=(
            [],
            SimpleNamespace(
                mode="platform",
                allowed_models=frozenset(),
                default_reflection_model=None,
                enabled_models=frozenset({"openrouter/openai/gpt-5.4-nano"}),
                enabled_embedding_models=frozenset(llm.SUPPORTED_EMBEDDING_MODEL_IDS),
                disabled_providers=frozenset({"openrouter"}),
                disabled_models=frozenset(),
                is_model_enabled=lambda _model_id: False,
            ),
            _HELPER_MODELS,
        )
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.put(
        "/llm/config/availability",
        json={
            "disabled_providers": ["openrouter"],
            "enabled_models": ["openrouter/openai/gpt-5.4-nano"],
        },
    )

    assert response.status_code == 200
    assert response.json()["disabled_providers"] == ["openrouter"]
    tenant_service.set_model_availability.assert_awaited_once_with(
        "tenant-a",
        disabled_providers=["openrouter"],
        enabled_models=["openrouter/openai/gpt-5.4-nano"],
        updated_by=_MACHINE_USER_ID,
    )


def test_set_llm_embedding_model_availability_for_admin_user(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    enabled_embedding_models = ["openai/text-embedding-3-large"]
    tenant_service = AsyncMock()
    _allow_all_scoped_pricing(tenant_service)
    tenant_service.set_embedding_model_availability = AsyncMock()
    tenant_service.get_model_configuration_snapshot = AsyncMock(
        return_value=(
            [],
            SimpleNamespace(
                mode="platform",
                allowed_models=frozenset(),
                default_reflection_model=None,
                enabled_models=frozenset({"openai/gpt-5.4-mini"}),
                enabled_embedding_models=frozenset(enabled_embedding_models),
                disabled_providers=frozenset({"openai"}),
                disabled_models=frozenset(),
                is_model_enabled=lambda model_id: model_id == "openai/gpt-5.4-mini",
            ),
            _HELPER_MODELS,
        )
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.put(
        "/llm/config/embedding-availability",
        json={"enabled_embedding_models": enabled_embedding_models},
    )

    assert response.status_code == 200
    assert response.json()["enabled_embedding_models"] == sorted(enabled_embedding_models)
    tenant_service.set_embedding_model_availability.assert_awaited_once_with(
        "tenant-a",
        enabled_embedding_models=enabled_embedding_models,
        updated_by=_MACHINE_USER_ID,
    )


def test_set_llm_embedding_model_availability_requires_tenant_admin():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _non_admin_user_principal
    client = TestClient(app)

    response = client.put(
        "/llm/config/embedding-availability",
        json={"enabled_embedding_models": ["openai/text-embedding-3-small"]},
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "This endpoint requires a tenant admin principal."}


def test_set_llm_embedding_model_availability_rejects_unknown_model(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)
    tenant_service = AsyncMock()
    tenant_service.set_embedding_model_availability = AsyncMock(
        side_effect=ValueError("Unsupported enabled embedding model id: 'openai/not-an-embedding'")
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.put(
        "/llm/config/embedding-availability",
        json={"enabled_embedding_models": ["openai/not-an-embedding"]},
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "Unsupported enabled embedding model id: 'openai/not-an-embedding'"}


def test_set_llm_embedding_model_availability_rejects_extra_fields():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    response = client.put(
        "/llm/config/embedding-availability",
        json={
            "enabled_embedding_models": ["openai/text-embedding-3-small"],
            "unexpected": True,
        },
    )

    assert response.status_code == 422


def test_set_llm_model_availability_requires_full_policy_payload():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    response = client.put("/llm/config/availability", json={"disabled_providers": ["xai"]})

    assert response.status_code == 422


def test_set_llm_model_availability_rejects_disabled_model_payload():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)

    response = client.put(
        "/llm/config/availability",
        json={
            "disabled_providers": [],
            "enabled_models": ["openai/gpt-5.4-mini"],
            "disabled_models": ["openai/gpt-5.4"],
        },
    )

    assert response.status_code == 422


def test_set_llm_model_availability_returns_unavailable_model_validation_error(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    unavailable_model = "openai/example/unpriced-model"
    tenant_service = AsyncMock()
    tenant_service.set_model_availability = AsyncMock(
        side_effect=ValueError(f"Unavailable enabled model id: {unavailable_model!r}")
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.put(
        "/llm/config/availability",
        json={"disabled_providers": [], "enabled_models": ["openai/gpt-5.4", unavailable_model]},
    )

    assert response.status_code == 400
    assert response.json() == {"detail": f"Unavailable enabled model id: {unavailable_model!r}"}


def test_set_llm_helper_models_saves_the_complete_admin_assignment(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_principal
    client = TestClient(app)
    tenant_service = AsyncMock()
    _allow_all_scoped_pricing(tenant_service)
    tenant_service.set_helper_models = AsyncMock(return_value=_HELPER_MODELS)
    tenant_service.get_model_configuration_snapshot = AsyncMock(
        return_value=(
            [],
            SimpleNamespace(
                mode="platform",
                allowed_models=frozenset(),
                default_reflection_model=None,
                enabled_models=frozenset({"openai/gpt-5.4-mini"}),
                enabled_embedding_models=frozenset(llm.SUPPORTED_EMBEDDING_MODEL_IDS),
                disabled_providers=frozenset(),
                disabled_models=frozenset(),
                is_model_enabled=lambda model_id: model_id == "openai/gpt-5.4-mini",
            ),
            _HELPER_MODELS,
        )
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.put(
        "/llm/config/helper-models",
        json={"helper_models": _HELPER_MODELS},
    )

    assert response.status_code == 200
    assert response.json()["helper_models"] == _HELPER_MODELS
    tenant_service.set_helper_models.assert_awaited_once_with(
        "tenant-a",
        _HELPER_MODELS,
        updated_by=_MACHINE_USER_ID,
    )


def test_set_llm_reflection_default_returns_unprocessable_for_invalid_model(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.set_default_reflection_model = AsyncMock(
        side_effect=ValueError("Model 'openai/not-in-the-catalog' is not available in this tenant.")
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.put(
        "/llm/config/reflection-default",
        json={"default_reflection_model": "openai/not-in-the-catalog"},
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "Model 'openai/not-in-the-catalog' is not available in this tenant."}


def test_delete_llm_configuration_returns_validation_error(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = AsyncMock()
    tenant_service.delete_tenant_key = AsyncMock(
        side_effect=ValueError(
            "BYO mode requires at least one supported embedding model so knowledge base ingestion and search "
            "continue to work."
        )
    )
    external_service = MagicMock()
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(llm, "get_tenant_external_api_key_service", lambda: external_service)

    response = client.delete("/llm/config/config-123")

    assert response.status_code == 400
    assert response.json() == {
        "detail": (
            "BYO mode requires at least one supported embedding model so knowledge base ingestion and search "
            "continue to work."
        )
    }
    external_service.invalidate_tenant_cache.assert_not_called()


def test_model_options_exactly_expose_complete_eligible_catalog_with_cost_metadata(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    _allow_scoped_pricing_except(tenant_service, {"openai/example-unpriced"})
    tenant_service.get_tenant_bedrock_discovered_model_ids = AsyncMock(return_value=frozenset())
    tenant_service.get_bedrock_accessible_model_ids = AsyncMock(
        side_effect=lambda *_args, **_kwargs: frozenset(
            model_id for model_id in get_supported_model_ids() if model_id.startswith("bedrock/")
        )
    )
    tenant_service.discover_tenant_bedrock_models = AsyncMock()
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    laguna_rates = {
        "openrouter/poolside/laguna-s-2.1": (0.00009, 0.00018, 0.000009, 1048576, 131072),
        "openrouter/poolside/laguna-s-2.1:free": (0.0, 0.0, 0.0, 262144, 32768),
        "openrouter/poolside/laguna-xs-2.1": (0.00006, 0.00012, 0.00003, 262144, 32768),
        "openrouter/poolside/laguna-xs-2.1:free": (0.0, 0.0, 0.0, 262144, 32768),
    }
    laguna_specs = {
        model_id: ModelSpec(
            provider="openrouter",
            name=model_id.removeprefix("openrouter/poolside/").replace("-", " ").title(),
            context_window=context_window,
            max_tokens=max_tokens,
            cost_per_1k_tokens={
                "input": input_rate,
                "output": output_rate,
                "cached": cached_rate,
                "cache_write": input_rate,
            },
            supported_sampling_params=frozenset(),
            released_at="2026-08-21",
            catalog_source="openrouter",
            supports_tools=True,
        )
        for model_id, (input_rate, output_rate, cached_rate, context_window, max_tokens) in laguna_rates.items()
    }

    discovered_specs = {
        **{model_id: spec for model_id, spec in laguna_specs.items() if model_id != "openrouter/poolside/laguna-s-2.1"},
        "openrouter/example/future-model": ModelSpec(
            provider="openrouter",
            name="Future Model",
            context_window=128000,
            max_tokens=8192,
            supported_sampling_params=frozenset(),
            released_at="2026-07-04",
            catalog_source="openrouter",
            supports_tools=True,
        ),
        "openrouter/example/no-tools": ModelSpec(
            provider="openrouter",
            name="No Tools",
            context_window=128000,
            max_tokens=8192,
            cost_per_1k_tokens={"input": 0.001, "output": 0.002, "cached": 0.001, "cache_write": None},
            supported_sampling_params=frozenset(),
            released_at="2026-07-04",
            catalog_source="openrouter",
            supports_tools=False,
        ),
        "openrouter/example/zero-write": ModelSpec(
            provider="openrouter",
            name="Zero Write",
            context_window=128000,
            max_tokens=8192,
            cost_per_1k_tokens={"input": 0.001, "output": 0.002, "cached": 0.001, "cache_write": 0.0},
            supported_sampling_params=frozenset(),
            released_at="2026-07-04",
            catalog_source="openrouter",
            supports_tools=True,
        ),
        "openai/example-unpriced": ModelSpec(
            provider="openai",
            name="Example Unpriced",
            context_window=128000,
            max_tokens=8192,
            supported_sampling_params=frozenset(),
            released_at="2026-07-04",
            catalog_source="openai_inventory",
            supports_tools=True,
        ),
    }
    available_model_ids = set(get_supported_model_ids()) - {"anthropic/claude-sonnet-4-20250514"} | {
        "openai/text-embedding-3-small",
        *laguna_specs,
        *discovered_specs,
    }
    expected_model_access_ids = {
        model_id
        for model_id in set(get_supported_model_ids()) | available_model_ids
        if get_model_category(model_id) == "chat"
    }
    set_catalog_model_specs(
        overrides={
            "openrouter/poolside/laguna-s-2.1": laguna_specs["openrouter/poolside/laguna-s-2.1"],
        },
        discovered=discovered_specs,
        available_model_ids=available_model_ids,
        snapshot_id="catalog:test",
    )
    expected_model_access_order = sort_model_ids_for_display(expected_model_access_ids)

    response = client.get("/llm/config/model-options")

    assert response.status_code == 200
    body = response.json()
    assert "models" not in body
    gpt_model = next(model for model in body["agentflow_catalog_models"] if model["id"] == "openai/gpt-5.4")
    openrouter_model = next(
        model for model in body["agentflow_catalog_models"] if model["id"] == "openrouter/openai/gpt-5.4-nano"
    )
    discovered_model = next(
        model for model in body["byo_credential_models"] if model["id"] == "openrouter/example/future-model"
    )
    zero_write_model = next(
        model for model in body["byo_credential_models"] if model["id"] == "openrouter/example/zero-write"
    )
    assert Decimal(gpt_model["cost_per_1k_tokens_exact"]["input"]) > 0
    assert gpt_model["context_window"] > 0
    assert gpt_model["supports_tools"] is True
    assert openrouter_model["provider"] == "openrouter"
    assert openrouter_model["category"] == "chat"
    assert discovered_model["catalog_source"] == "openrouter"
    assert discovered_model["cost_per_1k_tokens"] is None
    assert discovered_model["available"] is True
    unpriced_direct_model = next(
        model for model in body["agentflow_catalog_models"] if model["id"] == "openai/example-unpriced"
    )
    assert unpriced_direct_model["available"] is False
    assert unpriced_direct_model["availability_reason"] == (
        "Exact pricing metadata is unavailable; this model is retained for visibility."
    )
    unpriced_byo_model = next(
        model for model in body["byo_credential_models"] if model["id"] == "openai/example-unpriced"
    )
    assert unpriced_byo_model["available"] is False
    assert unpriced_byo_model["pricing_mode"] == "unavailable"
    actual_agentflow_ids = [model["id"] for model in body["agentflow_catalog_models"]]
    assert set(actual_agentflow_ids) == expected_model_access_ids
    assert actual_agentflow_ids == expected_model_access_order
    no_tools_model = next(
        model for model in body["agentflow_catalog_models"] if model["id"] == "openrouter/example/no-tools"
    )
    assert no_tools_model["available"] is False
    assert no_tools_model["availability_reason"] == (
        "AgentFlow has not verified tool-calling support for this provider model."
    )
    assert set(laguna_specs) <= {model["id"] for model in body["byo_credential_models"]}
    free_laguna = next(
        model for model in body["agentflow_catalog_models"] if model["id"] == "openrouter/poolside/laguna-xs-2.1:free"
    )
    assert free_laguna["cost_per_1k_tokens"] == {
        "input": 0,
        "output": 0,
        "cached": 0,
        "cache_write": 0,
    }
    assert free_laguna["cost_per_1k_tokens_exact"] == {
        "input": "0",
        "output": "0",
        "cached": "0",
        "cache_write": "0",
    }
    assert any(model["id"] == "openrouter/example/future-model" for model in body["agentflow_catalog_models"])
    # An unpublished bucket is sent as null, so the wire keeps it distinct from
    # a published zero — the pair billing must not confuse.
    assert no_tools_model["cost_per_1k_tokens"]["cache_write"] is None
    assert no_tools_model["cost_per_1k_tokens_exact"]["cache_write"] is None
    assert zero_write_model["cost_per_1k_tokens"]["cache_write"] == 0.0
    assert zero_write_model["cost_per_1k_tokens_exact"]["cache_write"] == "0"
    assert any(model["id"] == "anthropic/claude-sonnet-4-20250514" for model in body["agentflow_catalog_models"])
    assert not any(model["id"] == "openrouter/example/no-tools" for model in body["byo_credential_models"])
    bedrock_model = next(
        model
        for model in body["agentflow_catalog_models"]
        if model["provider"] == "bedrock" and model["available"] is True
    )
    assert bedrock_model["available"] is True
    assert bedrock_model["pricing_mode"] == "rate_card"
    # Bedrock keeps its published code rate table, so the exact projection is
    # populated alongside the captured provider rate card.
    assert bedrock_model["cost_per_1k_tokens_exact"]["input"] == "0.003"
    assert bedrock_model["cost_per_1k_tokens_exact"]["cache_write"] == "0.00375"
    embedding_models = [model for model in body["byo_credential_models"] if model["category"] == "embedding"]
    assert {model["id"] for model in embedding_models} == set(llm.SUPPORTED_EMBEDDING_MODEL_IDS)
    assert {model["provider"] for model in embedding_models} == {"openai", "bedrock", "openrouter"}
    assert "use_cases" not in body
    assert "use_case_options" not in body
    tenant_service.get_tenant_bedrock_discovered_model_ids.assert_awaited_once_with("tenant-a")
    tenant_service.discover_tenant_bedrock_models.assert_not_called()


def test_model_options_keeps_unpriced_models_visible_with_provider_verdict(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    _allow_scoped_pricing_except(tenant_service, {"openai/example-unpriced"})
    tenant_service.get_tenant_bedrock_discovered_model_ids = AsyncMock(return_value=frozenset())
    tenant_service.get_bedrock_accessible_model_ids = AsyncMock(return_value=frozenset())
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    specs = {
        "xai/example-receipt-settled": ModelSpec(
            provider="xai",
            name="Example Receipt Settled",
            context_window=128000,
            max_tokens=8192,
            supported_sampling_params=frozenset(),
            released_at="2026-07-04",
            catalog_source="xai_inventory",
            supports_tools=True,
        ),
        "openai/example-unpriced": ModelSpec(
            provider="openai",
            name="Example Unpriced",
            context_window=128000,
            max_tokens=8192,
            supported_sampling_params=frozenset(),
            released_at="2026-07-04",
            catalog_source="openai_inventory",
            supports_tools=True,
        ),
    }
    set_catalog_model_specs(
        overrides={},
        discovered=specs,
        available_model_ids=set(specs),
        snapshot_id="catalog:test",
    )
    response = client.get("/llm/config/model-options")

    assert response.status_code == 200
    body = response.json()
    catalog_models = {model["id"]: model for model in body["agentflow_catalog_models"]}
    assert catalog_models["xai/example-receipt-settled"]["cost_per_1k_tokens"] is None
    assert catalog_models["xai/example-receipt-settled"]["available"] is True
    assert catalog_models["xai/example-receipt-settled"]["availability_reason"] is None
    assert catalog_models["xai/example-receipt-settled"]["provider_accessible"] is True
    assert catalog_models["xai/example-receipt-settled"]["provider_access_reason"] is None
    assert catalog_models["openai/example-unpriced"]["available"] is False
    assert catalog_models["openai/example-unpriced"]["availability_reason"] == (
        "Exact pricing metadata is unavailable; this model is retained for visibility."
    )
    assert catalog_models["openai/example-unpriced"]["provider_accessible"] is True
    assert catalog_models["openai/example-unpriced"]["provider_access_reason"] is None
    credential_model_ids = {model["id"] for model in body["byo_credential_models"]}
    assert "xai/example-receipt-settled" in credential_model_ids
    assert "openai/example-unpriced" in credential_model_ids


def test_model_options_apply_platform_and_byo_credential_scope_pricing_independently(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    tenant_service.get_tenant_bedrock_discovered_model_ids = AsyncMock(return_value=frozenset())

    scope_priced_model = "openai/example-scope-priced"

    async def scoped_pricing(_tenant_id, model_ids, *, credential_mode):
        return {
            model_id: ResolvedModelPricing(
                priceable=(
                    model_id.startswith("openrouter/") or (credential_mode == "byo" and model_id == scope_priced_model)
                ),
                rate_card_id=(
                    "rate-card:byo:scope-priced"
                    if credential_mode == "byo" and model_id == scope_priced_model
                    else None
                ),
            )
            for model_id in model_ids
        }

    tenant_service.resolve_model_pricing_details = AsyncMock(side_effect=scoped_pricing)
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(
        llm,
        "get_model_access_catalog_ids",
        lambda: [scope_priced_model],
    )
    monkeypatch.setattr(
        llm,
        "get_supported_byo_model_ids",
        lambda: (scope_priced_model,),
    )

    set_catalog_model_specs(
        overrides={},
        discovered={
            scope_priced_model: ModelSpec(
                provider="openai",
                name="Scope-priced model",
                context_window=128000,
                max_tokens=8192,
                supported_sampling_params=frozenset(),
                released_at="2026-08-23",
                catalog_source="openai_inventory",
                supports_tools=True,
            )
        },
        available_model_ids={scope_priced_model},
        snapshot_id="catalog:scope-priced",
    )
    response = client.get("/llm/config/model-options")

    assert response.status_code == 200
    body = response.json()
    platform = {model["id"]: model for model in body["agentflow_catalog_models"]}
    byo = {model["id"]: model for model in body["byo_credential_models"]}
    assert platform[scope_priced_model]["available"] is False
    assert platform[scope_priced_model]["pricing_mode"] == "unavailable"
    assert platform[scope_priced_model]["availability_reason"] == (
        "Exact pricing metadata is unavailable; this model is retained for visibility."
    )
    assert byo[scope_priced_model]["available"] is True
    assert byo[scope_priced_model]["pricing_mode"] == "rate_card"
    assert byo[scope_priced_model]["rate_card_id"] == "rate-card:byo:scope-priced"
    assert byo[scope_priced_model]["availability_reason"] is None
    assert tenant_service.resolve_model_pricing_details.await_count == 2
    pricing_calls = {
        call.kwargs["credential_mode"]: call.args[1]
        for call in tenant_service.resolve_model_pricing_details.await_args_list
    }
    assert set(pricing_calls) == {"platform", "byo"}
    assert set(pricing_calls["platform"]) == set(platform)
    assert set(pricing_calls["byo"]) == set(byo)


def test_scope_rate_card_never_reuses_catalog_global_flattened_prices() -> None:
    option = llm._model_option_from_id("openai/gpt-5.5")
    scope_entry = ProviderRateEntry(
        model="openai/gpt-5.5",
        operation="chat_completion",
        meter="input_tokens",
        unit="token",
        unit_size=Decimal("1000"),
        unit_price=Decimal("0.00425"),
        dimensions={"service_tier": "default", "long_context_tier": "standard"},
    )

    annotated = llm._annotate_scope_pricing(
        option,
        pricing=ResolvedModelPricing(
            priceable=True,
            rate_card_id="rate-card:byo:custom",
            rate_card_source="tenant-contract",
            rate_card_source_version="contract-2026-08-23",
            rate_card_effective_from=datetime(2026, 8, 23, tzinfo=UTC),
            rate_card_entries=(scope_entry,),
        ),
        credential_mode="byo",
    )

    assert annotated.rate_card_id == "rate-card:byo:custom"
    assert annotated.rate_card_source == "tenant-contract"
    assert annotated.rate_card_source_version == "contract-2026-08-23"
    assert annotated.rate_card_entries == [scope_entry.canonical_payload()]
    assert annotated.cost_per_1k_tokens is None
    assert annotated.cost_per_1k_tokens_exact is None
    assert annotated.long_context_token_threshold is None
    assert annotated.long_context_cost_per_1k_tokens is None
    assert annotated.long_context_cost_per_1k_tokens_exact is None


def test_provider_denial_does_not_publish_inactive_rate_card_identity() -> None:
    option = llm._model_option_from_id("openai/gpt-5.5")
    scope_entry = ProviderRateEntry(
        model="openai/gpt-5.5",
        operation="chat_completion",
        meter="input_tokens",
        unit="token",
        unit_size=Decimal("1000"),
        unit_price=Decimal("0.00425"),
        dimensions={"service_tier": "default", "long_context_tier": "standard"},
    )

    annotated = llm._annotate_scope_pricing(
        option,
        pricing=ResolvedModelPricing(
            priceable=True,
            rate_card_id="rate-card:platform:custom",
            rate_card_source="platform-contract",
            rate_card_source_version="contract-2026-09-01",
            rate_card_effective_from=datetime(2026, 9, 1, tzinfo=UTC),
            rate_card_entries=(scope_entry,),
        ),
        credential_mode="platform",
        provider_access=llm.ProviderModelAccess(
            accessible=False,
            reason="The resolved provider credentials do not include this model.",
        ),
        require_provider_access=True,
    )

    assert annotated.available is False
    assert annotated.pricing_mode == "unavailable"
    assert annotated.rate_card_id is None
    assert annotated.rate_card_source is None
    assert annotated.rate_card_source_version is None
    assert annotated.rate_card_effective_from is None
    assert annotated.rate_card_entries is None


def test_model_options_uses_saved_bedrock_catalog_without_refresh(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    _allow_all_scoped_pricing(tenant_service)
    tenant_service.get_tenant_bedrock_discovered_model_ids = AsyncMock(
        return_value=frozenset(
            {
                "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
                "bedrock/amazon.nova-pro-v1:0",
            }
        )
    )
    tenant_service.get_bedrock_accessible_model_ids = AsyncMock(
        return_value=frozenset(
            {
                "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
                "bedrock/amazon.nova-pro-v1:0",
            }
        )
    )
    tenant_service.discover_tenant_bedrock_models = AsyncMock()
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.get("/llm/config/model-options")

    assert response.status_code == 200
    body = response.json()
    bedrock_model = next(
        model
        for model in body["byo_credential_models"]
        if model["id"] == "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"
    )
    assert bedrock_model["provider"] == "bedrock"
    assert bedrock_model["name"] == "Bedrock Claude 3.5 Haiku"
    assert bedrock_model["supports_vision"] is True
    assert not any(model["id"] == "bedrock/amazon.nova-pro-v1:0" for model in body["byo_credential_models"])
    assert any(
        model["id"] == "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0" for model in body["agentflow_catalog_models"]
    )
    tenant_service.get_tenant_bedrock_discovered_model_ids.assert_awaited_once_with("tenant-a")
    tenant_service.discover_tenant_bedrock_models.assert_not_called()


def test_model_option_prefers_active_snapshot_provenance(monkeypatch):
    monkeypatch.setattr(llm, "get_model_catalog_provenance", lambda _model_id: "openai_inventory:live")

    option = llm._model_option_from_id("openai/gpt-5.4-mini")

    assert option.catalog_source == "openai_inventory:live"


def test_model_options_refreshes_saved_bedrock_catalog(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    _allow_all_scoped_pricing(tenant_service)
    tenant_service.discover_tenant_bedrock_models = AsyncMock(
        return_value=[
            BedrockDiscoveredModel(id="bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"),
            BedrockDiscoveredModel(id="bedrock/amazon.nova-pro-v1:0"),
        ]
    )
    tenant_service.get_bedrock_accessible_model_ids = AsyncMock(
        return_value=frozenset(
            {
                "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
                "bedrock/amazon.nova-pro-v1:0",
            }
        )
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.get("/llm/config/model-options?refresh=true")

    assert response.status_code == 200
    body = response.json()
    assert any(
        model["id"] == "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0" for model in body["agentflow_catalog_models"]
    )
    bedrock_model = next(
        model
        for model in body["byo_credential_models"]
        if model["id"] == "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"
    )
    assert bedrock_model["provider"] == "bedrock"
    assert bedrock_model["name"] == "Bedrock Claude 3.5 Haiku"
    assert not any(model["id"] == "bedrock/amazon.nova-pro-v1:0" for model in body["byo_credential_models"])
    tenant_service.discover_tenant_bedrock_models.assert_awaited_once_with("tenant-a", refresh=True)


def test_model_options_refresh_surfaces_saved_bedrock_discovery_failure(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    tenant_service.discover_tenant_bedrock_models = AsyncMock(
        side_effect=ValueError("Bedrock model discovery failed for AWS credentials.")
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.get("/llm/config/model-options?refresh=true")

    assert response.status_code == 400
    assert response.json() == {"detail": "Bedrock model discovery failed for AWS credentials."}
    tenant_service.discover_tenant_bedrock_models.assert_awaited_once_with("tenant-a", refresh=True)


def test_discover_model_options_uses_unsaved_bedrock_credentials(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    tenant_service.discover_bedrock_models_from_payload = AsyncMock(
        return_value=[
            BedrockDiscoveredModel(id="bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"),
            BedrockDiscoveredModel(id="bedrock/amazon.nova-pro-v1:0"),
        ]
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.post(
        "/llm/config/model-options/discover",
        json={
            "provider": "bedrock",
            "auth_mode": "aws_credentials",
            "aws_region": "us-west-2",
            "aws_access_key_id": "AKIATEST",
            "aws_secret_access_key": "secret-test",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["agentflow_catalog_models"] == []
    bedrock_model = next(
        model
        for model in body["byo_credential_models"]
        if model["id"] == "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"
    )
    assert bedrock_model["provider"] == "bedrock"
    assert bedrock_model["name"] == "Bedrock Claude 3.5 Haiku"
    assert not any(model["id"] == "bedrock/amazon.nova-pro-v1:0" for model in body["byo_credential_models"])
    payload = tenant_service.discover_bedrock_models_from_payload.await_args.args[0]
    assert payload.auth_mode == "aws_credentials"
    assert payload.aws_region == "us-west-2"
    assert payload.aws_access_key_id == "AKIATEST"


def test_test_api_key_validates_requested_chat_and_embedding_models(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    validate = AsyncMock()
    monkeypatch.setattr(llm, "validate_candidate_provider_credentials", validate)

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
    validate.assert_awaited_once_with(
        provider="openai",
        api_key="sk-test",
        model_ids=["openai/gpt-5.4-mini", "openai/text-embedding-3-small"],
    )


def test_test_api_key_surfaces_non_billable_provider_validation_failure(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    monkeypatch.setattr(
        llm,
        "validate_candidate_provider_credentials",
        AsyncMock(side_effect=llm.ProviderCredentialValidationError("Provider credential validation failed")),
    )

    response = client.post(
        "/llm/config/test-key",
        json={"provider": "openai", "api_key": "invalid", "models": ["openai/gpt-5.4-mini"]},
    )

    assert response.status_code == 200
    assert response.json() == {
        "valid": False,
        "error": "API key validation failed.",
        "error_code": "provider_error",
        "provider": "openai",
        "model": None,
    }


def test_test_api_key_identifies_a_model_entitlement_failure(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    model_id = "openai/gpt-5.4-mini"
    monkeypatch.setattr(
        llm,
        "validate_candidate_provider_credentials",
        AsyncMock(
            side_effect=llm.ProviderCredentialValidationError(
                "missing model",
                code="model_not_accessible",
                model_id=model_id,
            )
        ),
    )

    response = client.post(
        "/llm/config/test-key",
        json={"provider": "openai", "api_key": "valid", "models": [model_id]},
    )

    assert response.json() == {
        "valid": False,
        "error": f"This API key does not include access to {model_id}.",
        "error_code": "model_not_accessible",
        "provider": "openai",
        "model": model_id,
    }


def test_test_api_key_validates_bedrock_aws_credentials(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = MagicMock()
    tenant_service.discover_bedrock_models_from_payload = AsyncMock(
        return_value=[BedrockDiscoveredModel(id="bedrock/anthropic.claude-3-5-haiku-20241022-v1:0")]
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.post(
        "/llm/config/test-key",
        json={
            "provider": "bedrock",
            "auth_mode": "aws_credentials",
            "aws_region": "us-west-2",
            "aws_access_key_id": "AKIATEST",
            "aws_secret_access_key": "secret-test",
            "aws_session_token": "session-test",
            "models": ["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"],
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "valid": True,
        "error": None,
        "tested_models": ["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"],
    }
    payload = tenant_service.discover_bedrock_models_from_payload.await_args.args[0]
    assert payload.aws_region == "us-west-2"
    assert payload.aws_access_key_id == "AKIATEST"
    assert payload.aws_session_token == "session-test"


def test_test_api_key_rejects_bedrock_model_not_returned_by_discovery(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = MagicMock()
    tenant_service.discover_bedrock_models_from_payload = AsyncMock(
        return_value=[BedrockDiscoveredModel(id="bedrock/amazon.nova-pro-v1:0")]
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.post(
        "/llm/config/test-key",
        json={
            "provider": "bedrock",
            "auth_mode": "aws_credentials",
            "aws_region": "us-west-2",
            "aws_access_key_id": "AKIATEST",
            "aws_secret_access_key": "secret-test",
            "models": ["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"],
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "valid": False,
        "error": "Model 'bedrock/anthropic.claude-3-5-haiku-20241022-v1:0' is not supported for provider 'bedrock'.",
    }


def test_test_api_key_rejects_bedrock_model_outside_supported_catalog(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = MagicMock()
    tenant_service.discover_bedrock_models_from_payload = AsyncMock(
        return_value=[BedrockDiscoveredModel(id="bedrock/amazon.nova-pro-v1:0")]
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.post(
        "/llm/config/test-key",
        json={
            "provider": "bedrock",
            "auth_mode": "aws_credentials",
            "aws_region": "us-west-2",
            "aws_access_key_id": "AKIATEST",
            "aws_secret_access_key": "secret-test",
            "models": ["bedrock/amazon.nova-pro-v1:0"],
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "valid": False,
        "error": "Model 'bedrock/amazon.nova-pro-v1:0' is not supported for provider 'bedrock'.",
    }


def test_test_api_key_requires_discovered_bedrock_model_to_be_in_supported_catalog(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = MagicMock()
    tenant_service.discover_bedrock_models_from_payload = AsyncMock(
        return_value=[BedrockDiscoveredModel(id="bedrock/amazon.nova-pro-v1:0")]
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.post(
        "/llm/config/test-key",
        json={
            "provider": "bedrock",
            "auth_mode": "aws_credentials",
            "aws_region": "us-west-2",
            "aws_access_key_id": "AKIATEST",
            "aws_secret_access_key": "secret-test",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "valid": False,
        "error": "No supported Bedrock chat models were returned by discovery.",
    }


def test_test_api_key_limits_requested_model_count(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    validate = AsyncMock()
    monkeypatch.setattr(llm, "validate_candidate_provider_credentials", validate)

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
    validate.assert_not_awaited()


def test_test_api_key_rejects_model_outside_provider(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    validate = AsyncMock()
    monkeypatch.setattr(llm, "validate_candidate_provider_credentials", validate)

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
    validate.assert_not_awaited()


def test_test_api_key_rejects_legacy_singular_model_field(monkeypatch):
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
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    validate = AsyncMock()
    monkeypatch.setattr(llm, "validate_candidate_provider_credentials", validate)

    response = client.post(
        "/llm/config/test-key",
        json={"provider": "openai", "api_key": "  "},
    )

    assert response.status_code == 200
    assert response.json() == {"valid": False, "error": "API key cannot be empty."}
    validate.assert_not_awaited()
