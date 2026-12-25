from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import llm
from agentflow_core.app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.model_registry import (
    ModelSpec,
    ReasoningCapabilities,
    get_model_category,
    get_supported_model_ids,
    sort_model_ids_for_display,
)
from agentflow_core.llm.provider_model_access import is_provider_model_access_probe_supported
from agentflow_core.llm.providers.bedrock_access import (
    BEDROCK_DISCOVERED_MODEL_IDS_KEY,
    BedrockDiscoveredModel,
    BedrockModelDiscoveryError,
)
from agentflow_core.llm.tenant_default_models import TenantProviderConfigurationSnapshot
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.tenant_models.model_settings import (
    SUPPORTED_PROVIDER_IDS,
    ModelAccessReferenced,
    ResolvedModelPricing,
)
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import helper_assignments

_MACHINE_USER_ID = PrincipalRef(
    provider="auth0",
    issuer="https://tenant.auth0.test",
    subject="contoso-api-client@clients",
    kind="service",
).user_id
_HELPER_MODELS = helper_assignments("openai/gpt-5.4-mini")


@pytest.fixture(autouse=True)
def _stub_provider_model_access(monkeypatch):
    async def resolve_access(*, model_ids, provider_snapshot=None, **_kwargs):
        # Full catalog reads reuse provider rows; the rerank-only picker has its own narrow probe.
        if provider_snapshot is not None:
            assert isinstance(provider_snapshot, TenantProviderConfigurationSnapshot)
        return {
            model_id: llm.ProviderModelAccess(
                accessible=True if is_provider_model_access_probe_supported(model_id) else None,
                reason=None,
            )
            for model_id in model_ids
        }

    monkeypatch.setattr("agentflow_core.llm.tenant_resolution.resolve_provider_model_access", resolve_access)


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(llm.internal_router)
    app.include_router(llm.router)
    return app


def _error_body(code: str, message: str) -> dict[str, object]:
    """The body production's ApiError handler renders: the code, the message and its deprecated detail mirror."""
    return {"code": code, "message": message, "request_id": "unknown", "details": None, "detail": message}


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
        subject="contoso-api-client@clients",
        kind="service",
    )
    return authenticated_principal_fixture(
        identity=identity,
        credential_identity=identity,
        email="service-user",
        tenant_name="tenant-a",
        name="contoso-api",
        auth0_client_id="contoso-api-client",
        token_scopes=["agentflow:admin", "agentflow:llm-key:resolve"],
        runtime_budget_context=tenant_budget_context("tenant-a"),
    )


async def _user_principal() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="tenant-a",
        name="Example User",
        principal_type="user",
        token_scopes=["agentflow:admin"],
        runtime_budget_context=tenant_budget_context("tenant-a"),
    )


async def _machine_generation_config_principal() -> AuthenticatedPrincipal:
    principal = await _machine_principal()
    return principal.model_copy(update={"token_scopes": [*principal.token_scopes, MACHINE_AGENT_CHAT_SCOPE]})


def test_validate_generation_configs_accepts_model_and_reasoning_changes_without_provider_calls(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_generation_config_principal
    tenant_service = MagicMock(side_effect=AssertionError("Validation must not resolve tenant credentials"))
    monkeypatch.setattr(llm, "get_tenant_llm_service", tenant_service)

    response = TestClient(app).post(
        "/internal/llm/config/validate",
        json={
            "configs": [
                {"model": "openai/gpt-5.4-mini"},
                {"model": "openai/gpt-5.4-mini", "reasoning": {"mode": "effort", "effort": "high"}},
                {"model": "openai/gpt-5.4-mini", "reasoning": {"mode": "disabled"}},
                {
                    "model": "anthropic/claude-sonnet-4-5-20250929",
                    "reasoning": {"mode": "budget", "reasoning_budget_tokens": 2048},
                },
                {
                    "model": "openrouter/qwen/qwen3-235b-a22b-thinking-2507",
                    "reasoning": {"mode": "enabled"},
                },
                {"model": "openrouter/openai/gpt-5.4-mini", "reasoning": {"mode": "effort", "effort": "low"}},
                {"reasoning": {"mode": "effort", "effort": "high"}},
                {"reasoning": None},
                {},
            ]
        },
    )

    assert response.status_code == 200
    assert response.json() == {"valid": True, "errors": []}
    tenant_service.assert_not_called()


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"reasoning": "high"}, "llm_config.reasoning is invalid"),
        ({"reasoning": {"mode": "effort", "effort": "unsupported"}}, "llm_config.reasoning is invalid"),
        ({"reasoning": {"mode": "disabled", "unexpected": True}}, "llm_config.reasoning is invalid"),
        (
            {"model": "openrouter/test/unknown-reasoning", "reasoning": {"mode": "effort", "effort": "low"}},
            "cannot prove support for explicit reasoning controls",
        ),
        (
            {"model": "openai/gpt-5.4-mini", "reasoning": {"mode": "budget", "reasoning_budget_tokens": 2048}},
            "does not support an explicit reasoning token budget",
        ),
        ({"reasoning_effort": "low"}, "llm_config contains unsupported keys: reasoning_effort"),
    ],
)
def test_validate_generation_configs_rejects_invalid_canonical_reasoning(config, message, register_model_specs):
    register_model_specs(
        {
            "openrouter/test/unknown-reasoning": ModelSpec(
                "Unknown reasoning metadata",
                128_000,
                "openrouter",
                reasoning=ReasoningCapabilities(),
                released_at="2026-11-04",
            )
        }
    )
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_generation_config_principal

    response = TestClient(app).post("/internal/llm/config/validate", json={"configs": [{}, config]})

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is False
    assert len(body["errors"]) == 1
    assert body["errors"][0]["index"] == 1
    assert body["errors"][0]["path"] == "config"
    assert message in body["errors"][0]["message"]


def test_validate_generation_configs_preserves_batch_indices_and_canonical_errors():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_generation_config_principal

    response = TestClient(app).post(
        "/internal/llm/config/validate",
        json={
            "configs": [
                {"model": "openai/gpt-5.4-mini", "reasoning": {"mode": "effort", "effort": "low"}},
                {"model": "openai/gpt-5.4-mini", "temperature": 0.2},
                {"reasoning_effort": "unsupported"},
                {"unknown_control": True},
                {"max_tokens": "100"},
            ]
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is False
    assert {error["index"] for error in body["errors"]} == {1, 2, 3, 4}
    assert all(error["path"] and error["message"] for error in body["errors"])
    assert "temperature" in body["errors"][0]["message"]
    assert "reasoning_effort" in body["errors"][1]["message"]
    assert "unknown_control" in body["errors"][2]["message"]
    assert "max_tokens" in body["errors"][3]["message"]


@pytest.mark.parametrize("configs", [[], [{}] * 101, [None], ["model"]])
def test_validate_generation_configs_rejects_malformed_or_out_of_bounds_input(configs):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_generation_config_principal

    response = TestClient(app).post("/internal/llm/config/validate", json={"configs": configs})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][:2] == ["body", "configs"]


def test_validate_generation_configs_accepts_maximum_batch():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _machine_generation_config_principal

    response = TestClient(app).post("/internal/llm/config/validate", json={"configs": [{}] * 100})

    assert response.status_code == 200
    assert response.json() == {"valid": True, "errors": []}


@pytest.mark.parametrize("principal", [_machine_principal, _user_principal])
def test_validate_generation_configs_requires_scoped_machine(principal):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = principal

    response = TestClient(app).post("/internal/llm/config/validate", json={"configs": [{}]})

    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"
    assert response.json()["message"] == "This endpoint requires a machine principal."


def test_validate_generation_configs_requires_authentication(monkeypatch):

    response = TestClient(_build_test_app()).post("/internal/llm/config/validate", json={"configs": [{}]})

    assert response.status_code == 401
    assert response.json() == _error_body("bearer_token_required", "Authentication required")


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
    client = TestClient(_build_test_app())

    response = client.get("/internal/llm/config/resolve-key/openai")

    assert response.status_code == 401
    assert response.json() == _error_body("bearer_token_required", "Authentication required")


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
    workspace_key = AsyncMock(return_value="tenant-reddit-secret")
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(llm, "resolve_external_api_key", workspace_key)

    response = client.get("/internal/llm/config/resolve-key/reddit_client_secret")

    assert response.status_code == 200
    assert response.json() == {"api_key": "tenant-reddit-secret"}
    workspace_key.assert_awaited_once_with("reddit_client_secret", tenant_id="tenant-a")
    tenant_service.get_api_key.assert_not_called()


def test_resolve_llm_api_key_rejects_user_principal():
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    response = client.get("/internal/llm/config/resolve-key/openai")

    assert response.status_code == 403
    assert response.json() == _error_body("machine_principal_required", "This endpoint requires a machine principal.")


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
        archived_at=None,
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
    )


def test_get_llm_configuration_allows_machine_principal(monkeypatch):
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
                configured_providers=SUPPORTED_PROVIDER_IDS,
                uses_byo=False,
                allowed_models=frozenset(),
                default_model=None,
                default_image_generation_model=None,
                default_decision_model=None,
                default_council_models=(),
                enabled_models=frozenset({"openai/gpt-5.4-mini"}),
                enabled_embedding_models=frozenset(llm.get_supported_embedding_model_ids()),
                disabled_providers=frozenset(),
                disabled_models=frozenset(),
                is_model_enabled=lambda model_id: model_id == "openai/gpt-5.4-mini",
            ),
            _HELPER_MODELS,
        )
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(
        "agentflow_core.llm.tenant_resolution.resolve_provider_model_access",
        AsyncMock(
            side_effect=lambda **kwargs: {
                model_id: llm.ProviderModelAccess(accessible=True) for model_id in kwargs["model_ids"]
            }
        ),
    )

    response = client.get("/llm/config")

    assert response.status_code == 200
    expected_provider_options = [
        option.model_dump() for option in llm._api_key_provider_options(SUPPORTED_PROVIDER_IDS)
    ]
    assert response.json() == {
        "mode": "platform",
        "configurations": [],
        "allowed_models": [],
        "enabled_models": ["openai/gpt-5.4-mini"],
        "available_chat_models": ["openai/gpt-5.4-mini"],
        "enabled_embedding_models": llm.sort_model_ids_for_display(llm.get_supported_embedding_model_ids()),
        "helper_models": _HELPER_MODELS,
        "resolved_helper_models": dict.fromkeys(_HELPER_MODELS, "openai/gpt-5.4-mini"),
        "default_model": None,
        "resolved_default_model": "openai/gpt-5.4-mini",
        "default_image_generation_model": None,
        "resolved_image_generation_model": None,
        "available_image_generation_models": [],
        "default_decision_model": None,
        "available_decision_models": [],
        "default_council_models": [],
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
                configured_providers=SUPPORTED_PROVIDER_IDS,
                uses_byo=False,
                allowed_models=frozenset(),
                default_model=None,
                default_image_generation_model=None,
                default_decision_model=None,
                default_council_models=(),
                enabled_models=frozenset({model_id}),
                enabled_embedding_models=frozenset(llm.get_supported_embedding_model_ids()),
                disabled_providers=frozenset(),
                disabled_models=frozenset(),
                is_model_enabled=lambda candidate: candidate == model_id,
            ),
            _HELPER_MODELS,
        )
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(
        "agentflow_core.llm.tenant_resolution.resolve_provider_model_access",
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


def test_rotated_byo_scope_keeps_accessible_model_selectable_without_a_card(monkeypatch):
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
        archived_at=None,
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
                uses_byo=True,
                allowed_models=frozenset({model_id}),
                default_model=None,
                default_image_generation_model=None,
                default_decision_model=None,
                default_council_models=(),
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
    assert body["available_chat_models"] == [model_id]
    tenant_service.resolve_model_pricing_details.assert_not_awaited()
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
    static_model = "anthropic/claude-sonnet-4-6"
    current_model = "openai/gpt-5.4-mini"
    image_model = "openai/gpt-image-2.6-flare"
    removed_model = "openai/model-removed-from-catalog"
    helper_models = dict.fromkeys(_HELPER_MODELS, static_model)
    tenant_service = AsyncMock()
    _allow_all_scoped_pricing(tenant_service)
    tenant_service.get_model_configuration_snapshot = AsyncMock(
        return_value=(
            [],
            SimpleNamespace(
                mode="platform",
                configured_providers=SUPPORTED_PROVIDER_IDS,
                uses_byo=False,
                allowed_models=frozenset(),
                default_model=None,
                default_image_generation_model=None,
                default_decision_model=None,
                default_council_models=(),
                enabled_models=frozenset({current_model, static_model, removed_model, image_model}),
                enabled_embedding_models=frozenset(llm.get_supported_embedding_model_ids()),
                disabled_providers=frozenset(),
                disabled_models=frozenset(),
                is_model_enabled=lambda model_id: model_id in {current_model, static_model, removed_model, image_model},
            ),
            helper_models,
        )
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials

    tenant_service.resolve_litellm_credentials = AsyncMock(
        return_value=ResolvedLiteLLMCredentials(params={"api_key": "local-image-test-key"})
    )
    monkeypatch.setattr("agentflow_core.tools.image_generation_service.get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(
        "agentflow_core.llm.tenant_resolution.resolve_provider_model_access",
        AsyncMock(
            side_effect=lambda **kwargs: {
                model_id: llm.ProviderModelAccess(accessible=model_id != static_model)
                for model_id in kwargs["model_ids"]
            }
        ),
    )
    response = client.get("/llm/config")

    assert response.status_code == 200
    body = response.json()
    assert body["enabled_models"] == llm.sort_model_ids_for_display(
        {current_model, static_model, removed_model, image_model}
    )
    assert body["available_chat_models"] == [current_model]
    assert set(body["helper_models"].values()) == {None}
    assert body["available_image_generation_models"] == [image_model]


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
        archived_at=None,
    )

    assert llm._configuration_response(config, tenant_id="tenant-a").has_custom_key is False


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
        archived_at=None,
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
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.delete("/llm/config/config-123")

    assert response.status_code == 200
    assert response.json() == {"success": True}
    tenant_service.delete_tenant_key.assert_awaited_once_with(
        tenant_id="tenant-a",
        config_uuid="config-123",
        user_id=_MACHINE_USER_ID,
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
    assert response.json()["code"] == "permission_denied"
    assert response.json()["message"] == "This endpoint requires a tenant admin principal."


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
        archived_at=None,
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
            BEDROCK_DISCOVERED_MODEL_IDS_KEY: ["bedrock/anthropic.claude-sonnet-5-5"],
        },
        allowed_models=["bedrock/anthropic.claude-sonnet-5-5"],
        key_last_four="test",
        pricing_authorization="standard_list",
        archived_at=None,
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
            "allowed_models": ["bedrock/anthropic.claude-sonnet-5-5"],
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
            BEDROCK_DISCOVERED_MODEL_IDS_KEY: ["bedrock/anthropic.claude-sonnet-5-5"],
        },
        "allowed_models": ["bedrock/anthropic.claude-sonnet-5-5"],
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
        allowed_models=["bedrock/anthropic.claude-sonnet-5-5"],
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
                allowed_models=["bedrock/anthropic.claude-sonnet-5-5"],
                model_preferences={
                    llm.BEDROCK_AUTH_MODE_KEY: "api_key",
                    llm.BEDROCK_REGION_KEY: "us-east-1",
                },
                key_last_four="test",
                archived_at=None,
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
            "allowed_models": ["bedrock/anthropic.claude-sonnet-5-5"],
        },
    )

    assert response.status_code == 400
    assert response.json() == _error_body("llm_configuration_invalid", "Bedrock api_key is required.")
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
        archived_at=None,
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
        archived_at=None,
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
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.post(
        "/llm/config",
        json={
            "provider": "perplexity",
            "api_key": "tenant-pplx",
        },
    )

    assert response.status_code == 400
    assert response.json() == _error_body(
        "external_provider_unsupported", "External providers are configured via /api/v1/integrations"
    )
    tenant_service.get_tenant_configurations.assert_not_called()


def test_save_llm_configuration_rejects_external_provider_before_model_preferences(monkeypatch):
    # Even with model_preferences present, an external provider is rejected with
    # the integrations-decoupling error (external providers never reach the
    # LLM-provider model-preference path).
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: AsyncMock())

    response = client.post(
        "/llm/config",
        json={
            "provider": "theirstack",
            "api_key": "tenant-jobs",
            "model_preferences": {"chat": "balanced"},
        },
    )

    assert response.status_code == 400
    assert response.json() == _error_body(
        "external_provider_unsupported", "External providers are configured via /api/v1/integrations"
    )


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
    assert response.json() == _error_body("llm_key_mode_invalid", "Save at least one tenant LLM provider key.")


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
                configured_providers=SUPPORTED_PROVIDER_IDS,
                uses_byo=False,
                allowed_models=frozenset(),
                default_model=None,
                default_image_generation_model=None,
                default_decision_model=None,
                default_council_models=(),
                enabled_models=frozenset({"anthropic/claude-haiku-4-5-20251001"}),
                enabled_embedding_models=frozenset(llm.get_supported_embedding_model_ids()),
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
                configured_providers=SUPPORTED_PROVIDER_IDS,
                uses_byo=False,
                allowed_models=frozenset(),
                default_model=None,
                default_image_generation_model=None,
                default_decision_model=None,
                default_council_models=(),
                enabled_models=frozenset({"openrouter/openai/gpt-5.4-nano"}),
                enabled_embedding_models=frozenset(llm.get_supported_embedding_model_ids()),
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
                configured_providers=SUPPORTED_PROVIDER_IDS,
                uses_byo=False,
                allowed_models=frozenset(),
                default_model=None,
                default_image_generation_model=None,
                default_decision_model=None,
                default_council_models=(),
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
    assert response.json()["code"] == "permission_denied"
    assert response.json()["message"] == "This endpoint requires a tenant admin principal."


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
    assert response.json() == _error_body(
        "embedding_availability_invalid", "Unsupported enabled embedding model id: 'openai/not-an-embedding'"
    )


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
    assert response.json() == _error_body(
        "model_availability_invalid", f"Unavailable enabled model id: {unavailable_model!r}"
    )


@pytest.mark.parametrize("operation", ["availability", "delete", "save", "mode"])
def test_model_access_removal_returns_agent_reference_conflict(monkeypatch, operation):
    app = _build_test_app()
    app.add_exception_handler(ApiError, api_error_handler)  # the body production renders
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    error = ModelAccessReferenced([("agent-a", "Support", "openai/gpt-5.4")], [], None)
    service = AsyncMock()
    service.set_model_availability.side_effect = error
    service.set_llm_key_mode.side_effect = error
    service.delete_tenant_key.side_effect = error
    service.get_tenant_configurations.return_value = [SimpleNamespace(provider="openai")]
    service.update_model_preferences.side_effect = error
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: service)

    if operation == "availability":
        response = client.put("/llm/config/availability", json={"disabled_providers": [], "enabled_models": []})
    elif operation == "delete":
        response = client.delete("/llm/config/00000000-0000-4000-8000-000000000001")
    elif operation == "mode":
        response = client.put("/llm/config/mode", json={"mode": "byo"})
    else:
        response = client.post("/llm/config", json={"provider": "openai", "allowed_models": []})

    assert response.status_code == 409
    conflict = {
        "code": "model_access_referenced",
        "message": str(error),
        "agent_ids": ["agent-a"],
        "agents": [{"id": "agent-a", "name": "Support"}],
        "model_ids": ["openai/gpt-5.4"],
    }
    assert response.json() == {
        "code": "model_access_referenced",
        "message": str(error),
        "details": conflict,
        "request_id": "unknown",
        "detail": conflict,
    }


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
                configured_providers=SUPPORTED_PROVIDER_IDS,
                uses_byo=False,
                allowed_models=frozenset(),
                default_model=None,
                default_image_generation_model=None,
                default_decision_model=None,
                default_council_models=(),
                enabled_models=frozenset({"openai/gpt-5.4-mini"}),
                enabled_embedding_models=frozenset(llm.get_supported_embedding_model_ids()),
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
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.delete("/llm/config/config-123")

    assert response.status_code == 400
    assert response.json() == _error_body(
        "llm_delete_invalid",
        (
            "BYO mode requires at least one supported embedding model so knowledge base ingestion and search "
            "continue to work."
        ),
    )


@pytest.fixture
def registered_embedding_model():
    from agentflow_core.extensions import register_platform_model_policy
    from agentflow_core.extensions.contributions import extension_contribution_registry

    snapshot = extension_contribution_registry.snapshot()
    model_id = "openai/extension-embedding-v1"
    register_platform_model_policy(
        "embedding-options-fixture",
        model_specs={
            model_id: ModelSpec(
                name="Extension embedding", provider="openai", context_window=8192, released_at="2026-01-01"
            )
        },
        platform_model_replacements={},
    )
    try:
        yield model_id
    finally:
        extension_contribution_registry.restore(snapshot)


@pytest.mark.parametrize("accessible", [True, False, None], ids=["listed", "not-entitled", "probe-unavailable"])
def test_decision_picker_exposes_workspace_model_to_users_without_exposing_admin_configuration(monkeypatch, accessible):
    model = "openrouter/typesafe/jev-1.14"
    service = MagicMock()
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="platform",
            configured_providers=frozenset({"openrouter"}),
            allowed_models=frozenset(),
            enabled_models=frozenset({model}),
            default_decision_model=model,
        )
    )
    service.get_tenant_configurations = AsyncMock()
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: service)
    monkeypatch.setattr(
        llm.tenant_resolution,
        "resolve_provider_model_access",
        AsyncMock(return_value={model: llm.ProviderModelAccess(accessible=accessible)}),
    )
    app = _build_test_app()

    async def reader():
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|workflow-author"),
            tenant_name="tenant-a",
            token_scopes=[MACHINE_AGENT_CHAT_SCOPE],
        )

    app.dependency_overrides[llm.get_current_principal] = reader
    client = TestClient(app)
    response = client.get("/llm/config/model-options?category=decision")
    assert response.status_code == 200
    assert response.json()["workspace_model"] == model
    assert {item["id"] for item in response.json()["agentflow_catalog_models"]} == set(llm.get_decision_model_ids())
    option = next(item for item in response.json()["agentflow_catalog_models"] if item["id"] == model)
    assert option["provider_accessible"] is accessible
    assert option["available"] is (accessible is True)
    if accessible is not True:
        assert option["availability_reason"]
    assert response.json()["byo_credential_models"] == []
    service.get_model_policy.assert_awaited_once_with("tenant-a")
    service.get_tenant_configurations.assert_not_awaited()
    assert client.get("/llm/config").status_code == 403
    assert client.get("/llm/config/model-options").status_code == 403


def test_model_options_exactly_expose_complete_eligible_catalog_with_cost_metadata(
    monkeypatch, registered_embedding_model, register_model_specs
):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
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
    available_model_ids = set(get_supported_model_ids()) - {"anthropic/claude-sonnet-4-6"} | {
        "openai/text-embedding-3-small",
        *laguna_specs,
        *discovered_specs,
    }
    expected_model_access_ids = {
        model_id
        for model_id in set(get_supported_model_ids()) | available_model_ids
        if get_model_category(model_id) == "chat"
    }
    register_model_specs(discovered_specs)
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
    # Dispatch sizes a receipt-settled model's hold from its published price, so without one it cannot run.
    assert (discovered_model["available"], discovered_model["pricing_mode"]) == (False, "unavailable")
    unpriced_direct_model = next(
        model for model in body["agentflow_catalog_models"] if model["id"] == "openai/example-unpriced"
    )
    assert (unpriced_direct_model["available"], unpriced_direct_model["pricing_mode"]) == (False, "unavailable")
    unpriced_byo_model = next(
        model for model in body["byo_credential_models"] if model["id"] == "openai/example-unpriced"
    )
    assert (unpriced_byo_model["available"], unpriced_byo_model["pricing_mode"]) == (False, "unavailable")
    for collection in ("agentflow_catalog_models", "byo_credential_models"):
        extension_option = next(model for model in body[collection] if model["id"] == registered_embedding_model)
        assert extension_option["category"] == "embedding"
        assert extension_option["provider"] == "openai"
        assert extension_option["context_window"] == 8192
    actual_agentflow_ids = [model["id"] for model in body["agentflow_catalog_models"]]
    assert set(actual_agentflow_ids) == (
        expected_model_access_ids
        | set(llm.get_supported_embedding_model_ids())
        | set(llm.SUPPORTED_RERANK_MODEL_IDS)
        | set(llm.get_image_generation_model_ids())
        | set(llm.get_decision_model_ids())
    )
    assert actual_agentflow_ids == list(
        dict.fromkeys(
            [
                *expected_model_access_order,
                *llm.get_supported_embedding_model_ids(),
                *sorted(llm.SUPPORTED_RERANK_MODEL_IDS),
                *llm.get_image_generation_model_ids(),
                *llm.get_decision_model_ids(),
            ]
        )
    )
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
    assert any(model["id"] == "anthropic/claude-sonnet-4-6" for model in body["agentflow_catalog_models"])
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
    assert bedrock_model["cost_per_1k_tokens_exact"]["input"] == "0.002"
    assert bedrock_model["cost_per_1k_tokens_exact"]["cache_write"] == "0.0025"
    embedding_models = [model for model in body["byo_credential_models"] if model["category"] == "embedding"]
    assert {model["id"] for model in embedding_models} == set(llm.get_supported_embedding_model_ids())
    assert {model["provider"] for model in embedding_models} == {"openai", "bedrock", "openrouter"}
    assert "use_cases" not in body
    assert "use_case_options" not in body
    tenant_service.get_tenant_bedrock_discovered_model_ids.assert_awaited_once_with("tenant-a", provider_snapshot=ANY)
    tenant_service.discover_tenant_bedrock_models.assert_not_called()


def test_model_options_keeps_unpriced_models_visible_with_provider_verdict(monkeypatch, register_model_specs):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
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
    register_model_specs(specs)
    response = client.get("/llm/config/model-options")

    assert response.status_code == 200
    body = response.json()
    catalog_models = {model["id"]: model for model in body["agentflow_catalog_models"]}
    # Listed with the provider's access verdict, but not selectable: dispatch could not price them.
    for model_id in ("xai/example-receipt-settled", "openai/example-unpriced"):
        model = catalog_models[model_id]
        assert (model["available"], model["pricing_mode"], model["provider_accessible"]) == (
            False,
            "unavailable",
            True,
        )
    assert catalog_models["xai/example-receipt-settled"]["cost_per_1k_tokens"] is None
    credential_model_ids = {model["id"] for model in body["byo_credential_models"]}
    assert "xai/example-receipt-settled" in credential_model_ids
    assert "openai/example-unpriced" in credential_model_ids


@pytest.mark.parametrize("model_count", [1, 10])
@pytest.mark.parametrize("titan_access", [True, False, None])
def test_model_options_check_access_per_scope_without_billing_reads(
    monkeypatch, model_count, titan_access, register_model_specs
):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
    tenant_service.get_tenant_bedrock_discovered_model_ids = AsyncMock(return_value=frozenset())
    titan = "bedrock/amazon.titan-embed-text-v2:0"

    async def bedrock_access(_tenant_id, *, credential_mode, **_kwargs):
        if titan_access is None:
            raise BedrockModelDiscoveryError("Provider unavailable")
        return frozenset({titan}) if credential_mode == "platform" and titan_access else frozenset()

    tenant_service.get_bedrock_accessible_model_ids = AsyncMock(side_effect=bedrock_access)
    tenant_service.resolve_model_pricing_details = AsyncMock(
        side_effect=AssertionError("Model access must not read billing prices")
    )
    model_ids = [f"openai/example-access-{index}" for index in range(model_count)]

    async def access(*, model_ids, credential_mode, **_kwargs):
        return {
            model_id: llm.ProviderModelAccess(
                accessible=credential_mode == "platform",
                reason=None if credential_mode == "platform" else "Credential does not include this model.",
            )
            for model_id in model_ids
        }

    access_probe = AsyncMock(side_effect=access)
    monkeypatch.setattr("agentflow_core.llm.tenant_resolution.resolve_provider_model_access", access_probe)
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(llm, "get_model_catalog_ids", lambda **_kwargs: model_ids)
    monkeypatch.setattr(llm, "get_supported_byo_model_ids", lambda: (*model_ids, titan))
    register_model_specs(
        {
            model_id: ModelSpec(
                provider="openai",
                name="Access model",
                context_window=128000,
                max_tokens=8192,
                supported_sampling_params=frozenset(),
                released_at="2026-08-23",
                catalog_source="openai_inventory",
                supports_tools=True,
            )
            for model_id in model_ids
        }
    )
    response = client.get("/llm/config/model-options")

    assert response.status_code == 200
    body = response.json()
    platform = {model["id"]: model for model in body["agentflow_catalog_models"]}
    byo = {model["id"]: model for model in body["byo_credential_models"]}
    expected_platform_ids = (
        set(model_ids)
        | set(llm.get_supported_embedding_model_ids())
        | set(llm.SUPPORTED_RERANK_MODEL_IDS)
        | set(llm.get_image_generation_model_ids())
        | set(llm.get_decision_model_ids())
    )
    assert set(platform) == expected_platform_ids
    assert set(byo) == set(model_ids) | {titan}
    assert platform["bedrock/amazon.titan-embed-text-v2:0"]["category"] == "embedding"
    assert platform[titan]["available"] is (titan_access is True)
    assert platform[titan]["cost_per_1k_tokens_exact"]["input"] == "0.00002"
    assert byo[titan]["available"] is False
    for model_id in model_ids:
        assert platform[model_id]["provider_accessible"] is True
        assert platform[model_id]["rate_card_id"] is None
        assert byo[model_id]["available"] is False
        assert byo[model_id]["availability_reason"] == "Credential does not include this model."
        assert byo[model_id]["pricing_mode"] == "unavailable"
    tenant_service.resolve_model_pricing_details.assert_not_awaited()
    assert tenant_service.get_bedrock_accessible_model_ids.await_count == 2
    assert access_probe.await_count == 2
    assert {call.kwargs["credential_mode"] for call in access_probe.await_args_list} == {"platform", "byo"}
    assert {call.kwargs["credential_mode"]: set(call.kwargs["model_ids"]) for call in access_probe.await_args_list} == {
        "platform": expected_platform_ids,
        "byo": set(model_ids) | {titan},
    }


@pytest.mark.parametrize("accessible", [True, False])
def test_access_annotations_preserve_catalog_prices_without_claiming_a_captured_card(accessible):
    option = llm._model_option_from_id("openai/gpt-5.5")
    annotated = llm._annotate_model_access(
        option,
        provider_access=llm.ProviderModelAccess(
            accessible=accessible,
            reason=None if accessible else "Credential does not include this model.",
        ),
        require_provider_access=True,
    )

    assert annotated.available is accessible
    assert annotated.pricing_mode == ("rate_card" if accessible else "unavailable")
    assert annotated.cost_per_1k_tokens_exact == option.cost_per_1k_tokens_exact
    assert annotated.cost_per_1k_tokens_exact is not None
    assert annotated.rate_card_id is None
    assert annotated.rate_card_entries is None


def test_model_options_uses_saved_bedrock_catalog_without_refresh(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
    _allow_all_scoped_pricing(tenant_service)
    tenant_service.get_tenant_bedrock_discovered_model_ids = AsyncMock(
        return_value=frozenset(
            {
                "bedrock/anthropic.claude-sonnet-5-5",
                "bedrock/amazon.nova-pro-v1:0",
            }
        )
    )
    tenant_service.get_bedrock_accessible_model_ids = AsyncMock(
        return_value=frozenset(
            {
                "bedrock/anthropic.claude-sonnet-5-5",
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
        model for model in body["byo_credential_models"] if model["id"] == "bedrock/anthropic.claude-sonnet-5-5"
    )
    assert bedrock_model["provider"] == "bedrock"
    assert bedrock_model["name"] == "Bedrock Claude Sonnet 5.5"
    assert bedrock_model["supports_vision"] is True
    assert bedrock_model["provider_accessible"] is True
    assert not any(model["id"] == "bedrock/amazon.nova-pro-v1:0" for model in body["byo_credential_models"])
    assert any(model["id"] == "bedrock/anthropic.claude-sonnet-5-5" for model in body["agentflow_catalog_models"])
    tenant_service.get_tenant_bedrock_discovered_model_ids.assert_awaited_once_with("tenant-a", provider_snapshot=ANY)
    tenant_service.discover_tenant_bedrock_models.assert_not_called()


def test_model_options_refreshes_saved_bedrock_catalog(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
    _allow_all_scoped_pricing(tenant_service)
    tenant_service.discover_tenant_bedrock_models = AsyncMock(
        return_value=[
            BedrockDiscoveredModel(id="bedrock/anthropic.claude-sonnet-5-5"),
            BedrockDiscoveredModel(id="bedrock/amazon.nova-pro-v1:0"),
        ]
    )
    tenant_service.get_bedrock_accessible_model_ids = AsyncMock(
        return_value=frozenset(
            {
                "bedrock/anthropic.claude-sonnet-5-5",
                "bedrock/amazon.nova-pro-v1:0",
            }
        )
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.get("/llm/config/model-options?refresh=true")

    assert response.status_code == 200
    body = response.json()
    assert any(model["id"] == "bedrock/anthropic.claude-sonnet-5-5" for model in body["agentflow_catalog_models"])
    bedrock_model = next(
        model for model in body["byo_credential_models"] if model["id"] == "bedrock/anthropic.claude-sonnet-5-5"
    )
    assert bedrock_model["provider"] == "bedrock"
    assert bedrock_model["name"] == "Bedrock Claude Sonnet 5.5"
    assert not any(model["id"] == "bedrock/amazon.nova-pro-v1:0" for model in body["byo_credential_models"])
    tenant_service.discover_tenant_bedrock_models.assert_awaited_once_with(
        "tenant-a", refresh=True, provider_snapshot=ANY
    )


def test_model_options_refresh_surfaces_saved_bedrock_discovery_failure(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
    tenant_service.discover_tenant_bedrock_models = AsyncMock(
        side_effect=ValueError("Bedrock model discovery failed for AWS credentials.")
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)

    response = client.get("/llm/config/model-options?refresh=true")

    assert response.status_code == 400
    assert response.json() == _error_body(
        "model_options_invalid", "Bedrock model discovery failed for AWS credentials."
    )
    tenant_service.discover_tenant_bedrock_models.assert_awaited_once_with(
        "tenant-a", refresh=True, provider_snapshot=ANY
    )


def test_discover_model_options_uses_unsaved_bedrock_credentials(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)
    tenant_service = MagicMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
    tenant_service.discover_bedrock_models_from_payload = AsyncMock(
        return_value=[
            BedrockDiscoveredModel(id="bedrock/anthropic.claude-sonnet-5-5"),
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
        model for model in body["byo_credential_models"] if model["id"] == "bedrock/anthropic.claude-sonnet-5-5"
    )
    assert bedrock_model["provider"] == "bedrock"
    assert bedrock_model["name"] == "Bedrock Claude Sonnet 5.5"
    assert bedrock_model["provider_accessible"] is True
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
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
    tenant_service.discover_bedrock_models_from_payload = AsyncMock(
        return_value=[BedrockDiscoveredModel(id="bedrock/anthropic.claude-sonnet-5-5")]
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
            "models": ["bedrock/anthropic.claude-sonnet-5-5"],
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "valid": True,
        "error": None,
        "tested_models": ["bedrock/anthropic.claude-sonnet-5-5"],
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
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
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
            "models": ["bedrock/anthropic.claude-sonnet-5-5"],
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "valid": False,
        "error": "Model 'bedrock/anthropic.claude-sonnet-5-5' is not supported for provider 'bedrock'.",
    }


def test_test_api_key_rejects_bedrock_model_outside_supported_catalog(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    client = TestClient(app)

    tenant_service = MagicMock()
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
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
    tenant_service.get_tenant_configurations = AsyncMock(return_value=[])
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


def test_workspace_pdf_default_and_resolved_choice_are_distinct(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[llm.get_current_principal] = _user_principal
    service = AsyncMock()
    service.get_pdf_vision_model.return_value = "native-only"
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: service)
    model = "openai/gpt-5.4-mini"
    monkeypatch.setattr(llm, "pdf_vision_choices", AsyncMock(return_value=(model, [model])))
    client = TestClient(app)
    endpoint = "/llm/config/pdf-vision"
    response = client.get(endpoint)
    assert response.status_code == 200
    assert response.json()["automatic"] == model
    assert response.json()["model"] == "native-only"
    assert [m["id"] for m in response.json()["choices"]] == [model]
    assert client.put(endpoint, json={"model": "disabled"}).status_code == 422
    service.set_pdf_vision_model.assert_not_awaited()
    response = client.put(endpoint, json={"model": model})
    assert response.status_code == 200
    assert response.json() == {"model": model}
    service.set_pdf_vision_model.assert_awaited_once_with("tenant-a", model, canonical_test_user_id("auth0|user_123"))
