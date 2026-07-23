from __future__ import annotations

from typing import Any

from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from app.endpoints import runtime_auth
from app.endpoints.principal_guards import AGENT_IDENTITY_WRITE_SCOPE, BRANDING_WRITE_SCOPE
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from config import settings as config_settings
from framework.identity.principal import PrincipalRef
from framework.plugins.contracts import AuthPrincipal, ScopeOption, ScopePath, ScopeRef, TenantMapping
from framework.plugins.registry import plugin_registry
from framework.services.scoped_config_effective_service import (
    EffectiveConfigSource,
    EffectiveScopedConfig,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeRuntimeAuthProvider:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.scopes = ("agentflow:admin", "agentflow:conversations", "agentflow:agent:chat")

    async def authenticate(self, *, token: str | None, headers=None, metadata=None) -> AuthPrincipal | None:
        self.calls.append({"token": token, "headers": dict(headers or {}), "metadata": dict(metadata or {})})
        if token != "external-runtime-token":
            return None
        return AuthPrincipal(
            provider="fake",
            issuer="https://issuer.example",
            subject="runtime|user-1",
            principal_type="user",
            user_id="plugin-mapped-user-99",
            email="runtime@example.com",
            display_name="Runtime User",
            scopes=self.scopes,
            metadata={
                "product_id": "demo-product",
                "account_id": "demo-account",
                "account_name": "Demo Account",
            },
        )


class _FakeTenantMappingProvider:
    async def resolve_tenant_mapping(
        self,
        *,
        principal: AuthPrincipal,
        scope: ScopeRef | None = None,
    ) -> TenantMapping | None:
        return TenantMapping(
            provider="fake",
            scope=ScopeRef(provider="fake", scope_type="product", scope_id="demo-product"),
            tenant_name="runtime_tenant",
            metadata={"mapping_id": "mapping-1"},
        )


class _FakeScopeResolver:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail

    async def resolve_scope_path(
        self,
        *,
        principal: AuthPrincipal,
        scope: ScopeRef,
    ) -> ScopePath | None:
        if self.fail:
            return None
        product = ScopeOption(
            ref=ScopeRef(provider="fake", scope_type="product", scope_id="demo-product"),
            display_name="Demo Product",
        )
        account = ScopeOption(
            ref=ScopeRef(provider="fake", scope_type="account", scope_id="demo-account"),
            display_name="Demo Account",
            parent_ref=product.ref,
        )
        return ScopePath(segments=(product, account))


class _FakeEffectiveConfigService:
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.config = config or {
            "features": {"runtimeScoped": True},
            "theme": {"density": "compact"},
        }

    async def get_effective_config(
        self,
        *,
        provider: str,
        path: tuple[ScopeRef, ...],
        tenant_baseline: dict[str, Any] | None = None,
    ) -> EffectiveScopedConfig:
        self.calls.append({"provider": provider, "path": path, "tenant_baseline": tenant_baseline})
        return EffectiveScopedConfig(
            provider=provider,
            path=path,
            config=self.config,
            sources=(
                EffectiveConfigSource(
                    source_type="tenant_baseline",
                    provider=provider,
                    scope_type=None,
                    scope_id=None,
                    display_name="Tenant baseline",
                    document={},
                ),
            ),
            resource_bindings=(),
            effective_resource_bindings=(),
            resource_binding_sources=(),
        )


@pytest.fixture
def registry_snapshot():
    snapshot = plugin_registry.snapshot()
    try:
        yield
    finally:
        plugin_registry.restore(snapshot)


@pytest.fixture
def configured_runtime(monkeypatch: pytest.MonkeyPatch, registry_snapshot):
    auth_provider = _FakeRuntimeAuthProvider()
    monkeypatch.setattr(config_settings, "AGENTFLOW_RUNTIME_AUTH_PROVIDER", "fake")
    monkeypatch.setattr(config_settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "fake")
    monkeypatch.setattr(config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fake")
    monkeypatch.setattr(
        config_settings.settings,
        "AGENTFLOW_RUNTIME_SESSION_SECRET",
        "test-runtime-session-secret-32-bytes",
    )
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_RUNTIME_SESSION_ISSUER", "agentflow-runtime-test")
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_RUNTIME_SESSION_AUDIENCE", "agentflow-api-test")
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_RUNTIME_SESSION_TTL_SECONDS", 600)
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_RUNTIME_SESSION_SCOPES", "")
    plugin_registry.register_runtime_auth_provider("fake", auth_provider, replace=True)
    plugin_registry.register_tenant_mapping_provider("fake", _FakeTenantMappingProvider(), replace=True)
    plugin_registry.register_scope_resolver("fake", _FakeScopeResolver(), replace=True)
    return auth_provider


def _test_app(effective_service: _FakeEffectiveConfigService) -> FastAPI:
    app = FastAPI()
    app.include_router(runtime_auth.router, prefix="/api/v1")
    app.dependency_overrides[runtime_auth.get_scoped_config_effective_service] = lambda: effective_service

    @app.get("/api/v1/probe")
    async def probe(current_user: AuthenticatedPrincipal = Depends(get_current_principal)):
        return {
            "tenant": current_user.tenant_name,
            "userId": current_user.user_id,
            "runtimeProvider": current_user.runtime_provider,
            "accountId": current_user.account_id,
            "context": runtime_auth.runtime_scoped_context_from_principal(current_user),
        }

    return app


@pytest.mark.asyncio
async def test_runtime_exchange_issues_scoped_session_for_existing_principal(configured_runtime):
    effective_service = _FakeEffectiveConfigService()
    app = _test_app(effective_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={"token": "external-runtime-token", "metadata": {"launch": "worker"}},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        probe = await client.get(
            "/api/v1/probe",
            headers={"Authorization": f"Bearer {body['accessToken']}"},
        )

    assert body["tenant"] == "runtime_tenant"
    assert body["accountId"] == "demo-account"
    assert body["capabilities"] == {
        "canManageTenant": True,
        "canManageBranding": True,
        "canManageAgentIdentity": True,
        "canChat": True,
        "canUseConversations": True,
    }
    assert body["scopedContext"]["scopePath"][-1]["scopeId"] == "demo-account"
    assert body["scopedContext"]["effectiveConfig"] == {
        "features": {"runtimeScoped": True},
        "theme": {"density": "compact"},
    }
    assert effective_service.calls == [
        {
            "provider": "fake",
            "path": (
                ScopeRef(provider="fake", scope_type="product", scope_id="demo-product"),
                ScopeRef(provider="fake", scope_type="account", scope_id="demo-account"),
            ),
            "tenant_baseline": None,
        }
    ]
    assert configured_runtime.calls[0]["metadata"] == {"launch": "worker"}

    assert probe.status_code == 200, probe.text
    probe_body = probe.json()
    assert probe_body["tenant"] == "runtime_tenant"
    assert (
        probe_body["userId"]
        == PrincipalRef(
            provider="fake",
            issuer="https://issuer.example",
            subject="runtime|user-1",
            kind="human",
        ).user_id
    )
    assert probe_body["runtimeProvider"] == "fake"
    assert probe_body["accountId"] == "demo-account"
    assert probe_body["context"]["effectiveConfig"]["features"]["runtimeScoped"] is True


@pytest.mark.asyncio
async def test_runtime_exchange_rejects_invalid_effective_settings(configured_runtime):
    effective_service = _FakeEffectiveConfigService({"settings": {"model": {"selectedModel": "unsupported/model"}}})
    app = _test_app(effective_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={"token": "external-runtime-token"},
        )

    assert response.status_code == 500
    assert response.json() == {"detail": "Runtime effective config violates the settings contract."}


@pytest.mark.asyncio
async def test_runtime_exchange_falls_back_to_tenant_session_when_scope_resolution_fails(
    configured_runtime,
):
    plugin_registry.register_scope_resolver("fake", _FakeScopeResolver(fail=True), replace=True)
    effective_service = _FakeEffectiveConfigService()
    app = _test_app(effective_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={"token": "external-runtime-token"},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["tenant"] == "runtime_tenant"
    assert body["scopedContext"]["scopePath"] == []
    assert body["scopedContext"]["effectiveConfig"] == {}
    assert body["scopedContext"]["fallback"] == {
        "tenantLevel": True,
        "reason": "scope_resolution_unavailable",
    }
    assert "scope_resolution_unavailable" in body["scopedContext"]["warnings"]
    assert effective_service.calls == []


@pytest.mark.asyncio
async def test_runtime_exchange_accepts_authorization_bearer_token(configured_runtime):
    effective_service = _FakeEffectiveConfigService()
    app = _test_app(effective_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            headers={"Authorization": "Bearer external-runtime-token"},
        )

    assert response.status_code == 200, response.text
    assert response.json()["tenant"] == "runtime_tenant"
    assert configured_runtime.calls[0]["token"] == "external-runtime-token"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scopes", "expected"),
    [
        (
            (BRANDING_WRITE_SCOPE, AGENT_IDENTITY_WRITE_SCOPE),
            {
                "canManageTenant": False,
                "canManageBranding": True,
                "canManageAgentIdentity": True,
                "canChat": False,
                "canUseConversations": False,
            },
        ),
        (
            ("agentflow:*",),
            {
                "canManageTenant": True,
                "canManageBranding": True,
                "canManageAgentIdentity": True,
                "canChat": True,
                "canUseConversations": True,
            },
        ),
        (
            ("agentflow:conversations",),
            {
                "canManageTenant": False,
                "canManageBranding": False,
                "canManageAgentIdentity": False,
                "canChat": False,
                "canUseConversations": True,
            },
        ),
    ],
    ids=["narrow-settings", "wildcard", "ordinary"],
)
async def test_runtime_exchange_reports_tenant_setting_capabilities(
    configured_runtime,
    scopes: tuple[str, ...],
    expected: dict[str, bool],
):
    configured_runtime.scopes = scopes
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={"token": "external-runtime-token"},
        )

    assert response.status_code == 200, response.text
    assert response.json()["capabilities"] == expected
