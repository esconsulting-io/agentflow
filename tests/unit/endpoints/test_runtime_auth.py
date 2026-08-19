from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
import jwt
import pytest

from app.endpoints import runtime_auth
from app.endpoints.principal_guards import AGENT_IDENTITY_WRITE_SCOPE, BRANDING_WRITE_SCOPE
from app.endpoints.shared import BaseAgentRequest
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from config import settings as config_settings
from framework.execution.scoped_runtime import apply_runtime_effective_resources_to_request
from framework.identity.principal import PrincipalRef
from framework.plugins.contracts import AuthPrincipal, ScopeOption, ScopePath, ScopeRef, TenantMapping
from framework.plugins.registry import plugin_registry
from framework.services.scoped_config_effective_service import (
    EffectiveConfigSource,
    EffectiveResourceBinding,
    EffectiveResourceBindingSource,
    EffectiveScopedConfig,
)
from framework.services.scoped_resource_binding_service import ScopedResourceBinding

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
            claims={
                "given_name": "Ada",
                "family_name": "Lovelace",
            },
            scopes=self.scopes,
            # The provider owns its vocabulary and declares its own public surface.
            # source_token and untrusted_internal_value are deliberately undeclared.
            public_metadata_keys=("product_id", "account_id", "account_name"),
            metadata={
                "product_id": "demo-product",
                "account_id": "demo-account",
                "account_name": "Demo Account",
                "source_token": "external-runtime-token",
                "untrusted_internal_value": "must-not-reach-browser",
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


def _resource_binding(
    *,
    binding_id: str,
    scope_type: str,
    scope_id: str,
    resource_type: str,
    resource_id: str,
    binding_action: str,
    binding_document: dict[str, Any] | None = None,
) -> ScopedResourceBinding:
    return ScopedResourceBinding(
        id=binding_id,
        provider="fake",
        scope_type=scope_type,
        scope_id=scope_id,
        resource_type=resource_type,
        resource_id=resource_id,
        binding_action=binding_action,
        binding_document=binding_document or {},
        inheritance_policy="inherit",
        included_external_scope_ids=[],
        excluded_external_scope_ids=[],
        created_at=None,
        updated_at=None,
    )


def _resource_binding_source(binding: ScopedResourceBinding) -> EffectiveResourceBindingSource:
    return EffectiveResourceBindingSource(
        source_type="local" if binding.scope_type == "account" else "inherited",
        provider=binding.provider,
        scope_type=binding.scope_type,
        scope_id=binding.scope_id,
        resource_type=binding.resource_type,
        resource_id=binding.resource_id,
        binding_action=binding.binding_action,
        binding_document=binding.binding_document,
        binding_id=binding.id,
    )


class _FakeEffectiveConfigService:
    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        resource_bindings: tuple[ScopedResourceBinding, ...] = (),
        effective_resource_bindings: tuple[EffectiveResourceBinding, ...] = (),
        resource_binding_sources: tuple[EffectiveResourceBindingSource, ...] = (),
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.config = config or {
            "features": {"runtimeScoped": True},
            "theme": {"density": "compact"},
        }
        self.resource_bindings = resource_bindings
        self.effective_resource_bindings = effective_resource_bindings
        self.resource_binding_sources = resource_binding_sources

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
            resource_bindings=self.resource_bindings,
            effective_resource_bindings=self.effective_resource_bindings,
            resource_binding_sources=self.resource_binding_sources,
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
            "name": current_user.name,
            "context": runtime_auth.runtime_scoped_context_from_principal(current_user),
        }

    @app.post("/api/v1/probe/chat")
    async def probe_chat(
        body: BaseAgentRequest,
        current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    ):
        apply_runtime_effective_resources_to_request(body, current_user)
        return {
            "knowledgeBases": body.knowledge_bases,
            "skills": body.skills,
            "artifacts": body.artifacts,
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
        "canManageTenant": False,
        "canManageBranding": False,
        "canManageAgentIdentity": False,
        "canChat": True,
        "canUseConversations": True,
    }
    assert body["scope"] == "agentflow:conversations agentflow:agent:chat"
    assert body["scopedContext"]["scopePath"][-1]["scopeId"] == "demo-account"
    assert body["scopedContext"]["effectiveConfig"] == {
        "features": {"runtimeScoped": True},
        "theme": {"density": "compact"},
    }
    assert body["scopedContext"]["effectiveConfigDetail"]["effectiveResourceBindings"] is None
    assert body["scopedContext"]["effectiveConfigDetail"]["governedResourceTypes"] is None
    assert "source_token" not in body["scopedContext"]["metadata"]
    assert "source_token" not in body["scopedContext"]["principal"]["metadata"]
    assert "untrusted_internal_value" not in body["scopedContext"]["metadata"]
    assert "external-runtime-token" not in response.text
    claims = jwt.decode(
        body["accessToken"],
        "test-runtime-session-secret-32-bytes",
        algorithms=["HS256"],
        audience="agentflow-api-test",
        issuer="agentflow-runtime-test",
    )
    assert "external-runtime-token" not in str(claims)
    assert "source_token" not in str(claims)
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
    assert probe_body["name"] == "Runtime User"
    assert probe_body["context"]["effectiveConfig"]["features"]["runtimeScoped"] is True


@pytest.mark.asyncio
async def test_runtime_exchange_projects_effective_resource_policy_into_chat_request(configured_runtime):
    inherited_kb_add = _resource_binding(
        binding_id="binding-kb-product",
        scope_type="product",
        scope_id="demo-product",
        resource_type="knowledge_base",
        resource_id="kb-inherited",
        binding_action="add",
        binding_document={"label": "Product KB"},
    )
    local_kb_remove = _resource_binding(
        binding_id="binding-kb-account",
        scope_type="account",
        scope_id="demo-account",
        resource_type="knowledge_base",
        resource_id="kb-inherited",
        binding_action="remove",
    )
    inherited_skill_add = _resource_binding(
        binding_id="binding-skill-product",
        scope_type="product",
        scope_id="demo-product",
        resource_type="skill",
        resource_id="skill-bound",
        binding_action="add",
        binding_document={"limits": {"top_k": 8}},
    )
    local_skill_override = _resource_binding(
        binding_id="binding-skill-account",
        scope_type="account",
        scope_id="demo-account",
        resource_type="skill",
        resource_id="skill-bound",
        binding_action="override",
        binding_document={"limits": {"top_k": 3}},
    )
    raw_bindings = (inherited_kb_add, inherited_skill_add, local_kb_remove, local_skill_override)
    effective_service = _FakeEffectiveConfigService(
        {
            "resources": {
                "knowledge_bases": ["kb-from-config"],
                "skills": ["skill-from-config"],
                "artifacts": ["artifact-from-config"],
            }
        },
        resource_bindings=raw_bindings,
        effective_resource_bindings=(
            EffectiveResourceBinding(
                resource_type="skill",
                resource_id="skill-bound",
                binding_document={"limits": {"top_k": 3}},
                source_type="local",
                provider="fake",
                scope_type="account",
                scope_id="demo-account",
                binding_id="binding-skill-account",
            ),
        ),
        resource_binding_sources=tuple(_resource_binding_source(binding) for binding in raw_bindings),
    )
    app = _test_app(effective_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchange = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={"token": "external-runtime-token"},
        )
        assert exchange.status_code == 200, exchange.text
        exchange_body = exchange.json()
        chat_probe = await client.post(
            "/api/v1/probe/chat",
            headers={"Authorization": f"Bearer {exchange_body['accessToken']}"},
            json={
                "message": "Use the scoped resources.",
                "message_id": "eabafc90-8845-4c4b-8820-bc8f37fb4751",
            },
        )

    detail = exchange_body["scopedContext"]["effectiveConfigDetail"]
    assert [binding["binding_action"] for binding in detail["resourceBindings"]] == [
        "add",
        "add",
        "remove",
        "override",
    ]
    assert detail["effectiveResourceBindings"] == [
        {
            "resource_type": "skill",
            "resource_id": "skill-bound",
            "binding_document": {"limits": {"top_k": 3}},
            "source_type": "local",
            "provider": "fake",
            "scope_type": "account",
            "scope_id": "demo-account",
            "binding_id": "binding-skill-account",
        }
    ]
    assert detail["governedResourceTypes"] == ["knowledge_base", "skill"]
    assert chat_probe.status_code == 200, chat_probe.text
    assert chat_probe.json() == {
        "knowledgeBases": [],
        "skills": ["skill-bound"],
        "artifacts": ["artifact-from-config"],
    }


@pytest.mark.asyncio
async def test_runtime_exchange_projects_policy_resolving_to_no_resources_as_empty(configured_runtime):
    remove_binding = _resource_binding(
        binding_id="binding-kb-account",
        scope_type="account",
        scope_id="demo-account",
        resource_type="knowledge_base",
        resource_id="kb-inherited",
        binding_action="remove",
    )
    effective_service = _FakeEffectiveConfigService(
        {"resources": {"knowledge_bases": ["kb-from-config"]}},
        resource_bindings=(remove_binding,),
        resource_binding_sources=(_resource_binding_source(remove_binding),),
    )
    app = _test_app(effective_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={"token": "external-runtime-token"},
        )

    assert response.status_code == 200, response.text
    detail = response.json()["scopedContext"]["effectiveConfigDetail"]
    assert detail["effectiveResourceBindings"] == []
    assert detail["governedResourceTypes"] == ["knowledge_base"]


@pytest.mark.asyncio
async def test_runtime_exchange_rejects_invalid_effective_settings(configured_runtime):
    effective_service = _FakeEffectiveConfigService({"settings": {"general": {"showReasoning": "yes"}}})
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
    "provider_scopes",
    [
        (BRANDING_WRITE_SCOPE, AGENT_IDENTITY_WRITE_SCOPE),
        ("agentflow:*",),
        ("agentflow:conversations",),
    ],
    ids=["narrow-settings", "wildcard", "ordinary"],
)
async def test_runtime_exchange_does_not_promote_provider_scopes_when_config_is_empty(
    configured_runtime,
    provider_scopes: tuple[str, ...],
):
    configured_runtime.scopes = provider_scopes
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={"token": "external-runtime-token"},
        )

    assert response.status_code == 200, response.text
    assert response.json()["scope"] == "agentflow:conversations agentflow:agent:chat"
    assert response.json()["capabilities"] == {
        "canManageTenant": False,
        "canManageBranding": False,
        "canManageAgentIdentity": False,
        "canChat": True,
        "canUseConversations": True,
    }


class TestRuntimePrincipalMetadataIsProviderOwned:
    """Core must not know provider scope vocabulary.

    Regression coverage: core previously hardcoded an allowlist of Xplor terms
    (hq_id, product_id, product_account_id, xas_account_id) to decide what
    entered a browser session. Providers own their vocabulary; core forwards
    exactly what a provider declares public and interprets none of it.
    """

    @staticmethod
    def _principal(**overrides: object) -> AuthPrincipal:
        defaults: dict[str, object] = {
            "provider": "fake",
            "issuer": "https://issuer.example",
            "subject": "user-1",
            "metadata": {"alpha": "a", "beta": "b", "secret": "must-not-leak"},
            "public_metadata_keys": ("alpha", "beta"),
        }
        defaults.update(overrides)
        return AuthPrincipal(**defaults)  # type: ignore[arg-type]

    def test_forwards_only_the_keys_the_provider_declares(self) -> None:
        result = runtime_auth._runtime_principal_metadata(self._principal())

        assert result == {"alpha": "a", "beta": "b"}

    def test_a_provider_declaring_nothing_exposes_nothing(self) -> None:
        result = runtime_auth._runtime_principal_metadata(self._principal(public_metadata_keys=()))

        assert result == {}

    def test_declared_but_absent_keys_are_skipped(self) -> None:
        result = runtime_auth._runtime_principal_metadata(self._principal(public_metadata_keys=("alpha", "never_set")))

        assert result == {"alpha": "a"}

    def test_core_holds_no_provider_vocabulary(self) -> None:
        source = Path(runtime_auth.__file__).read_text(encoding="utf-8")

        # Scoped to what this change removed. The pre-existing account concept
        # (accountId wire field, _account_id metadata lookup) is tracked
        # separately and deliberately not asserted here.
        for term in ("hq_id", "hq_name", "product_id", "product_name", "xas_account_id"):
            assert term not in source, f"core must not reference provider term {term!r}"
