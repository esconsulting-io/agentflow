from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
import uuid

from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
import jwt
from pydantic import SecretStr
import pytest

from agentflow_core.app.endpoints import execution as execution_routes, member_access, request_context, runtime_auth
from agentflow_core.app.endpoints.principal_guards import AGENT_IDENTITY_WRITE_SCOPE, BRANDING_WRITE_SCOPE
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.app.middleware.auth import (
    get_current_principal,
    principals as auth_principals,
    runtime_session as auth_runtime_session,
    verifiers as auth_verifiers,
)
from agentflow_core.budget.contributions import restore_budget_contributions, snapshot_budget_contributions
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.config import settings as config_settings
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.execution.runtime_scope_keys import policy_digest
from agentflow_core.execution.runtime_sessions import (
    RuntimeSessionReplayError,
    RuntimeSessionSnapshot,
    runtime_context_digest,
)
from agentflow_core.execution.scoped_runtime import apply_runtime_effective_resources_to_request
from agentflow_core.extensions import (
    ScopeLevel,
    TenantAccess,
    register_budget_primary_context_provider,
    runtime_session_service as runtime_sessions,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.plugins.contracts import (
    AuthPrincipal,
    PluginProviderUnavailableError,
    ScopeOption,
    ScopePath,
    ScopeRef,
    TenantMapping,
)
from agentflow_core.plugins.registry import ProviderKind, plugin_registry
from agentflow_core.scoping.resource_binding_writes import ScopedResourceBinding
from agentflow_core.scoping.scoped_config_effective_service import (
    EffectiveConfigSource,
    EffectiveResourceBinding,
    EffectiveResourceBindingSource,
    EffectiveResourceDecision,
    EffectiveScopedConfig,
)
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.settings import user_settings_fixture


def _error_message(response) -> str:
    """The error text of a plain or coded (``ApiError``) body; a coded body's ``detail`` mirrors its ``message``."""
    body = response.json()
    if "message" in body:
        assert body["detail"] == body["message"]
    return body["detail"]


def _replace_provider(kind: ProviderKind, provider_id: str, provider: object) -> None:
    providers = plugin_registry.snapshot()
    plugin_registry.restore({**providers, kind: {**providers[kind], provider_id: provider}})


@pytest.mark.protected_behavior("security-0280")
async def test_signed_customer_session_cannot_discover_or_execute_admin_only_agent(configured_runtime, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from agentflow_core.app import agent_start_service as execution
    from agentflow_core.app.endpoints import agents, shared
    from agentflow_core.bundled.agents.main_agent import MainAgent
    from agentflow_core.bundled.agents.resource_author_agent import ResourceAuthorAgent

    main = MainAgent()
    author = ResourceAuthorAgent()
    main_id = main.config.id
    author_id = author.config.id
    assert main_id is not None and author_id is not None
    execute = Mock(side_effect=AssertionError("Denied authoring must never execute"))
    monkeypatch.setattr(author, "run", execute)
    monkeypatch.setattr(agents, "get_agent_registry", lambda: object())
    monkeypatch.setattr(
        agents,
        "list_agent_catalog",
        AsyncMock(
            return_value=[
                (main, {"id": main_id, "name": main.name, "parent_ids": []}),
                (author, {"id": author_id, "name": author.name, "parent_ids": []}),
            ]
        ),
    )
    monkeypatch.setattr(
        shared,
        "get_agent_registry",
        lambda: SimpleNamespace(
            get_agent_by_id=AsyncMock(return_value=author),
        ),
    )
    monkeypatch.setattr(execution, "load_user_settings", AsyncMock(return_value=user_settings_fixture()))
    monkeypatch.setattr(request_context, "is_tenant_admin_principal", AsyncMock(return_value=False))
    app = _test_app(_FakeEffectiveConfigService(), configured_runtime.snapshot_service)
    _mount_agent_catalog(app)
    app.include_router(execution_routes.router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        assert exchanged.status_code == 200, exchanged.text
        headers = {"Authorization": f"Bearer {exchanged.json()['accessToken']}"}
        catalog = await client.get("/api/v1/agents", headers=headers)
        assert catalog.status_code == 200
        assert catalog.json() == [{"id": main_id, "name": main.name}]
        denied = await client.post(
            f"/api/v1/agents/{author_id}/chat",
            headers=headers,
            json={
                "message": "Create a tool",
                "message_id": "customer-authoring-denied",
                "stream": False,
            },
        )
        assert denied.status_code == 403, denied.text
        assert _error_message(denied) == "Tenant admin permission required for this agent."
    execute.assert_not_called()


def _assert_runtime_session_failure(response, status: int, reason: str, caplog) -> None:
    """The client gets authored copy for the status; the raiser's detail is only logged."""
    assert response.status_code == status
    expected = runtime_auth._RUNTIME_SESSION_FAILURES.get(status, runtime_auth._RUNTIME_SESSION_UNAVAILABLE)
    assert response.json() == {"detail": expected}
    logged = [
        record.data for record in caplog.records if getattr(record, "event", None) == "runtime_auth.session_refused"
    ]
    assert logged[-1] == {"status_code": status, "reason": reason}


class _FakeRuntimeAuthProvider:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.scopes = ("agentflow:admin", "agentflow:conversations", "agentflow:agent:chat")
        self.assert_scope = True
        self.tenant_name: str | None = None

    async def authenticate(self, *, token: str | None, headers=None, metadata=None) -> AuthPrincipal | None:
        self.calls.append({"token": token, "headers": dict(headers or {}), "metadata": dict(metadata or {})})
        if token != "external-runtime-token":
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
        return AuthPrincipal(
            provider="fake",
            issuer="https://issuer.example",
            subject="runtime|user-1",
            principal_type="user",
            tenant_name=self.tenant_name,
            user_id="plugin-mapped-user-99",
            email="runtime@example.com",
            display_name="Runtime User",
            claims={
                "given_name": "Ada",
                "family_name": "Lovelace",
            },
            scopes=self.scopes,
            asserted_scope=ScopePath(segments=(product, account)) if self.assert_scope else None,
            # The provider owns its vocabulary and declares its own public surface.
            # source_token and untrusted_internal_value are deliberately undeclared.
            public_metadata_keys=("product_id", "account_id", "account_name"),
            runtime_metadata_keys=("product_id", "account_id"),
            metadata={
                "product_id": "demo-product",
                "account_id": "demo-account",
                "account_name": "Demo Account",
                "source_token": "external-runtime-token",
                "untrusted_internal_value": "must-not-reach-browser",
            },
        )


class _FakeTenantMappingProvider:
    def __init__(
        self,
        tenant_name: str = "runtime_tenant",
        *,
        unavailable: bool = False,
        generic_failure: bool = False,
        missing: bool = False,
    ) -> None:
        self.tenant_name = tenant_name
        self.unavailable = unavailable
        self.generic_failure = generic_failure
        self.missing = missing

    async def resolve_tenant_mapping(
        self,
        *,
        principal: AuthPrincipal,
        scope: ScopeRef | None = None,
    ) -> TenantMapping | None:
        if self.unavailable:
            raise PluginProviderUnavailableError("tenant directory unavailable")
        if self.generic_failure:
            raise TimeoutError("tenant directory timed out")
        if self.missing:
            return None
        return TenantMapping(
            provider="fake",
            scope=ScopeRef(provider="fake", scope_type="product", scope_id="demo-product"),
            tenant_name=self.tenant_name,
            metadata={"mapping_id": "mapping-1"},
        )


class _FakeScopeResolver:
    def __init__(self, *, fail: bool = False, reject_validation: bool = False) -> None:
        self.fail = fail
        self.reject_validation = reject_validation
        self.unavailable = False
        self.resolved_account_id = "demo-account"
        self.validation_calls: list[tuple[ScopeRef, ...]] = []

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
            ref=ScopeRef(provider="fake", scope_type="account", scope_id=self.resolved_account_id),
            display_name="Demo Account",
            parent_ref=product.ref,
        )
        return ScopePath(segments=(product, account))

    async def resolve_validated_scope_path(
        self,
        *,
        principal: AuthPrincipal,
        path: tuple[ScopeRef, ...],
    ) -> ScopePath:
        self.validation_calls.append(path)
        if self.unavailable:
            raise PluginProviderUnavailableError("scope directory unavailable")
        if self.reject_validation:
            raise ValueError("scope ancestry changed")
        resolved = await self.resolve_scope_path(principal=principal, scope=path[-1])
        assert resolved is not None
        return resolved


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
        resource_decisions: tuple[EffectiveResourceDecision, ...] = (),
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.tenant_contexts: list[str | None] = []
        self.config = config or {
            "features": {"runtimeScoped": True},
            "theme": {"density": "compact"},
        }
        self.resource_bindings = resource_bindings
        self.effective_resource_bindings = effective_resource_bindings
        self.resource_binding_sources = resource_binding_sources
        self.resource_decisions = resource_decisions

    async def get_effective_config(
        self,
        *,
        provider: str,
        path: tuple[ScopeRef, ...],
        tenant_baseline: dict[str, Any] | None = None,
    ) -> EffectiveScopedConfig:
        self.tenant_contexts.append(get_current_tenant())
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
            resource_decisions=self.resource_decisions,
        )


class _FakeSnapshotService:
    """Stands in for the snapshot tables behind the real runtime-session persistence code."""

    def __init__(self) -> None:
        self.snapshots: dict[uuid.UUID, RuntimeSessionSnapshot] = {}
        self.generations: dict[uuid.UUID, int] = {}
        self.revoked: set[uuid.UUID] = set()
        # One entry per persisted snapshot: the verified profile observation time, or None.
        self.profile_observations: list[Any] = []
        self._pending_profile_observed_at: Any = None

    async def database(self) -> Any:
        @asynccontextmanager
        async def begin():
            yield

        @asynccontextmanager
        async def session_factory():
            yield SimpleNamespace(begin=begin)

        return SimpleNamespace(async_session_factory=session_factory)

    async def record_profiles(self, _session: Any, observations: list[Any]) -> None:
        self._pending_profile_observed_at = observations[0].observed_at

    async def issue(self, _session: Any, **kwargs: Any) -> RuntimeSessionSnapshot:
        self.profile_observations.append(self._pending_profile_observed_at)
        self._pending_profile_observed_at = None
        family = kwargs["session_family"]
        generation = self.generations.get(family, 0) + 1
        self.generations[family] = generation
        document = kwargs["context_document"]
        snapshot = RuntimeSessionSnapshot(
            snapshot_id=uuid.uuid4(),
            session_family=family,
            generation=generation,
            context_digest=runtime_context_digest(document),
            context_document=document,
            canonical_partition_key=kwargs["canonical_partition_key"],
            policy_revision=kwargs["policy_revision"],
            policy_digest=kwargs["policy_digest"],
        )
        self.snapshots[snapshot.snapshot_id] = snapshot
        return snapshot

    async def load(self, **kwargs: Any) -> RuntimeSessionSnapshot:
        snapshot = self.snapshots[kwargs["snapshot_id"]]
        # Rotation fence: the family generation must still be current.
        rotated = (
            snapshot.session_family != kwargs["session_family"]
            or snapshot.generation != kwargs["generation"]
            or snapshot.context_digest != kwargs["context_digest"]
            or self.generations[snapshot.session_family] != snapshot.generation
        )
        # Policy fence: revocation, stamped when scoped policy changes.
        if rotated or snapshot.snapshot_id in self.revoked:
            raise RuntimeSessionReplayError("generation or policy changed")
        return snapshot

    def revoke(self, snapshot_id: uuid.UUID) -> None:
        self.revoked.add(snapshot_id)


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
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_RUNTIME_AUTH_PROVIDER", "fake")
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "fake")
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fake")
    monkeypatch.setattr(config_settings.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    monkeypatch.setattr(
        config_settings.settings,
        "AGENTFLOW_RUNTIME_SESSION_SECRET",
        SecretStr("test-runtime-session-secret-32-bytes"),
    )
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_RUNTIME_SESSION_ISSUER", "agentflow-runtime-test")
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_RUNTIME_SESSION_AUDIENCE", "agentflow-api-test")
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_RUNTIME_SESSION_TTL_SECONDS", 600)
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_RUNTIME_SESSION_SCOPES", "")
    _replace_provider("runtime_auth", "fake", auth_provider)
    _replace_provider("tenant_mapping", "fake", _FakeTenantMappingProvider())
    scope_resolver = _FakeScopeResolver()
    _replace_provider("scope_resolver", "fake", scope_resolver)
    snapshot_service = _FakeSnapshotService()
    auth_provider.snapshot_service = snapshot_service
    auth_provider.scope_resolver = scope_resolver
    monkeypatch.setattr(runtime_sessions, "get_database", snapshot_service.database)
    monkeypatch.setattr(runtime_sessions, "record_profiles", snapshot_service.record_profiles)
    monkeypatch.setattr(runtime_sessions, "issue_runtime_snapshot_in_session", snapshot_service.issue)
    monkeypatch.setattr(auth_runtime_session, "load_runtime_snapshot", snapshot_service.load)
    return auth_provider


def _mount_agent_catalog(app: FastAPI) -> None:
    """The agent listing's catalog read and authorization, without the full summary projection."""
    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints import agents

    app.add_exception_handler(ApiError, api_error_handler)

    @app.get("/api/v1/agents")
    async def list_agents(
        include_unavailable: bool = False, current_user: AuthenticatedPrincipal = Depends(get_current_principal)
    ):
        await agents._require_reader(current_user, include_unavailable)
        catalog, _parents = await agents._catalog(current_user, include_unavailable=include_unavailable)
        return [payload for _entry, payload in catalog.values()]


def _test_app(
    effective_service: _FakeEffectiveConfigService,
    snapshot_service: _FakeSnapshotService | None = None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(runtime_auth.router, prefix="/api/v1")
    app.dependency_overrides[runtime_auth.get_scoped_config_effective_service] = lambda: effective_service
    _ = snapshot_service  # persistence is faked at the database collaborators, not injected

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


@pytest.mark.protected_behavior("security-0257")
@pytest.mark.parametrize("partition_enabled", [True, False])
async def test_runtime_exchange_issues_scoped_session_for_existing_principal(
    configured_runtime, monkeypatch, partition_enabled
):
    monkeypatch.setattr(config_settings.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", partition_enabled)
    budget_tenant_contexts: list[str | None] = []
    budget_contribution_snapshot = snapshot_budget_contributions()

    async def mapped_tenant_budget_provider(*, tenant_name: str, **_kwargs):
        budget_tenant_contexts.append(get_current_tenant())
        return tenant_budget_context(tenant_name)

    register_budget_primary_context_provider(mapped_tenant_budget_provider)
    effective_service = _FakeEffectiveConfigService(
        resource_decisions=(
            EffectiveResourceDecision(
                version="v1",
                resource_type="tool",
                resource_id="slack-reaction",
                strategy="enablement",
                binding_action="remove",
                enabled=False,
                binding_document={},
                source_type="inherited",
                provider="fake",
                scope_type="account",
                scope_id="demo-account",
                binding_id="binding-1",
            ),
        )
    )
    app = _test_app(effective_service, configured_runtime.snapshot_service)

    try:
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
    finally:
        restore_budget_contributions(budget_contribution_snapshot)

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
    assert body["scopedContext"]["effectiveConfigDetail"]["effectiveResourceBindings"] == []
    assert body["scopedContext"]["effectiveConfigDetail"]["governedResourceTypes"] == ["knowledge_base"]
    assert body["scopedContext"]["effectiveConfigDetail"]["resourceDecisions"][0]["enabled"] is False
    assert body["scopedContext"]["effectiveConfigDetail"]["toolDecisions"][0]["resource_id"] == "slack-reaction"
    assert "metadata" not in body["scopedContext"]
    assert "principal" not in body["scopedContext"]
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
    assert "runtime" not in claims
    persisted_snapshot = configured_runtime.snapshot_service.snapshots[uuid.UUID(claims["snapshot_id"])]
    persisted_runtime = persisted_snapshot.context_document["runtime"]
    assert persisted_snapshot.canonical_partition_key == canonical_scope_partition(
        "runtime_tenant", persisted_runtime["scopePath"]
    )
    assert persisted_runtime["scopePartitionEnforced"] is partition_enabled
    assert persisted_snapshot.policy_digest == policy_digest(persisted_runtime)
    # MCP's metadata allowlist still governs what the session records.
    assert "source_token" not in persisted_runtime["metadata"]
    assert "source_token" not in persisted_runtime["principal"]["metadata"]
    assert "untrusted_internal_value" not in persisted_runtime["metadata"]
    assert "account_name" not in persisted_runtime["principal"]["metadata"]
    claims = jwt.decode(body["accessToken"], options={"verify_signature": False})
    assert "runtime" not in claims
    assert "budgetContext" not in body["scopedContext"]
    prohibited_claims = {
        "account_id",
        "budgetContext",
        "email",
        "name",
        "policy_snapshot_digest",
        "policy_snapshot_id",
        "policy_snapshot_revision",
        "provider",
        "runtime",
        "scope_partition",
        "scope_path",
    }
    assert prohibited_claims.isdisjoint(claims)
    assert claims["jti"]
    assert claims["snapshot_id"]
    assert claims["session_family"] == body["sessionFamily"]
    assert claims["generation"] == 1
    assert len(claims["context_digest"]) == 64
    persisted_snapshot = configured_runtime.snapshot_service.snapshots[uuid.UUID(claims["snapshot_id"])]
    persisted_context = persisted_snapshot.context_document["runtime"]
    assert persisted_context["budgetContext"]["funderSubject"] == {
        "provider": "default",
        "subjectType": "tenant",
        "subjectId": "runtime_tenant",
        "displayName": "runtime_tenant",
    }
    assert "primarySubject" not in persisted_context["budgetContext"]
    assert persisted_context["budgetContext"]["actorSubject"] == {
        "provider": "fake",
        "subjectType": "user",
        "subjectId": "plugin-mapped-user-99",
        "displayName": "Runtime User",
    }
    assert "budgetContext" not in body["scopedContext"]
    assert "principal" not in body["scopedContext"]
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
    assert effective_service.tenant_contexts == ["runtime_tenant"]
    assert budget_tenant_contexts == ["runtime_tenant"]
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


@pytest.mark.protected_behavior("security-0265")
async def test_runtime_exchange_rotation_invalidates_old_token_in_same_session_family(configured_runtime):
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        family = first.json()["sessionFamily"]
        second = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={"token": "external-runtime-token", "sessionFamily": family},
        )
        stale = await client.get(
            "/api/v1/probe",
            headers={"Authorization": f"Bearer {first.json()['accessToken']}"},
        )
        current = await client.get(
            "/api/v1/probe",
            headers={"Authorization": f"Bearer {second.json()['accessToken']}"},
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert stale.status_code == 401
    assert stale.json()["detail"] == "Runtime session is stale or invalid."
    assert current.status_code == 200
    claims = jwt.decode(second.json()["accessToken"], options={"verify_signature": False})
    assert claims["generation"] == 2


@pytest.mark.protected_behavior("security-0269")
async def test_runtime_refresh_requires_live_session(configured_runtime, monkeypatch):
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/v1/auth/runtime/refresh")

    assert response.status_code == 401
    assert response.json() == {"detail": "Authentication required"}
    assert configured_runtime.calls == []


@pytest.mark.protected_behavior("security-0270")
async def test_runtime_refresh_rotates_live_session_without_reusing_external_assertion(configured_runtime):
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={"token": "external-runtime-token"},
        )
        refreshed = await client.post(
            "/api/v1/auth/runtime/refresh",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )
        assert refreshed.status_code == 200, refreshed.text
        stale = await client.get(
            "/api/v1/probe",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )
        stale_refresh = await client.post(
            "/api/v1/auth/runtime/refresh",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )
        current = await client.get(
            "/api/v1/probe",
            headers={"Authorization": f"Bearer {refreshed.json()['accessToken']}"},
        )

    assert exchanged.status_code == 200
    assert refreshed.json()["sessionFamily"] == exchanged.json()["sessionFamily"]
    assert configured_runtime.snapshot_service.profile_observations[0] is not None
    assert configured_runtime.snapshot_service.profile_observations[1] is None
    assert len(configured_runtime.calls) == 1
    assert configured_runtime.calls[0]["token"] == "external-runtime-token"
    assert stale.status_code == 401
    assert stale.json() == {"detail": "Runtime session is stale or invalid."}
    assert stale_refresh.status_code == 401
    assert stale_refresh.json() == {"detail": "Runtime session is stale or invalid."}
    assert current.status_code == 200
    claims = jwt.decode(refreshed.json()["accessToken"], options={"verify_signature": False})
    assert claims["generation"] == 2


@pytest.mark.protected_behavior("security-0273")
async def test_runtime_request_admission_rejects_a_changed_hierarchy(configured_runtime):
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        assert exchanged.status_code == 200, exchanged.text
        configured_runtime.scope_resolver.resolved_account_id = "moved-account"
        denied = await client.get(
            "/api/v1/probe",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )

    assert denied.status_code == 401
    assert denied.json() == {"detail": "Runtime session scope authority is stale or invalid."}


@pytest.mark.protected_behavior("security-0274")
async def test_runtime_request_admission_rejects_a_changed_scope_provider(configured_runtime, monkeypatch):
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        assert exchanged.status_code == 200, exchanged.text
        _replace_provider("scope_resolver", "replacement", _FakeScopeResolver())
        monkeypatch.setattr(config_settings.settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "replacement")
        denied = await client.get(
            "/api/v1/probe",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )

    assert denied.status_code == 401
    assert denied.json() == {"detail": "Runtime session scope authority is stale or invalid."}


@pytest.mark.protected_behavior("security-0272")
async def test_runtime_request_admission_fails_closed_during_scope_provider_outage(configured_runtime):
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        assert exchanged.status_code == 200, exchanged.text
        configured_runtime.scope_resolver.unavailable = True
        denied = await client.get(
            "/api/v1/probe",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )

    assert denied.status_code == 503
    assert denied.json() == {"detail": "Runtime session scope verification is temporarily unavailable."}


@pytest.mark.protected_behavior("security-0271")
@pytest.mark.parametrize("partition_enabled", [False, True])
async def test_runtime_request_admission_allows_an_explicit_tenant_level_session(
    configured_runtime, monkeypatch, partition_enabled
):
    monkeypatch.setattr(config_settings.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", partition_enabled)
    configured_runtime.assert_scope = False
    configured_runtime.tenant_name = "runtime_tenant"
    _replace_provider("scope_resolver", "fake", _FakeScopeResolver(fail=True))
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        assert exchanged.status_code == 200, exchanged.text
        admitted = await client.get(
            "/api/v1/probe",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )

    assert exchanged.json()["scopedContext"]["scopePath"] == []
    assert admitted.status_code == 200, admitted.text


@pytest.mark.protected_behavior("security-0275")
async def test_runtime_request_admission_rejects_a_malformed_scope_path(configured_runtime):
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        assert exchanged.status_code == 200, exchanged.text
        claims = jwt.decode(exchanged.json()["accessToken"], options={"verify_signature": False})
        snapshot = configured_runtime.snapshot_service.snapshots[uuid.UUID(claims["snapshot_id"])]
        snapshot.context_document["runtime"]["scopePath"] = {"scopeId": "demo-account"}
        denied = await client.get(
            "/api/v1/probe",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )

    assert denied.status_code == 401
    assert denied.json() == {"detail": "Runtime session scope authority is stale or invalid."}


@pytest.mark.protected_behavior("security-0266")
async def test_runtime_refresh_rebuilds_effective_resources_without_reusing_external_assertion(configured_runtime):
    old_binding = _resource_binding(
        binding_id="binding-old",
        scope_type="account",
        scope_id="demo-account",
        resource_type="knowledge_base",
        resource_id="kb-old",
        binding_action="add",
    )
    effective_service = _FakeEffectiveConfigService(
        resource_bindings=(old_binding,),
        effective_resource_bindings=(
            EffectiveResourceBinding(
                resource_type="knowledge_base",
                resource_id="kb-old",
                binding_document={},
                source_type="local",
                provider="fake",
                scope_type="account",
                scope_id="demo-account",
                binding_id="binding-old",
            ),
        ),
        resource_binding_sources=(_resource_binding_source(old_binding),),
    )
    app = _test_app(effective_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        assert exchanged.status_code == 200, exchanged.text

        new_binding = _resource_binding(
            binding_id="binding-new",
            scope_type="account",
            scope_id="demo-account",
            resource_type="knowledge_base",
            resource_id="kb-new",
            binding_action="add",
        )
        effective_service.resource_bindings = (new_binding,)
        effective_service.effective_resource_bindings = (
            EffectiveResourceBinding(
                resource_type="knowledge_base",
                resource_id="kb-new",
                binding_document={},
                source_type="local",
                provider="fake",
                scope_type="account",
                scope_id="demo-account",
                binding_id="binding-new",
            ),
        )
        effective_service.resource_binding_sources = (_resource_binding_source(new_binding),)

        refreshed = await client.post(
            "/api/v1/auth/runtime/refresh",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )
        assert refreshed.status_code == 200, refreshed.text
        probe = await client.post(
            "/api/v1/probe/chat",
            headers={"Authorization": f"Bearer {refreshed.json()['accessToken']}"},
            json={"message": "Use current policy.", "message_id": "b1ffba1d-4bb3-4de9-9486-f9d86e6da145"},
        )

    assert probe.status_code == 200
    assert probe.json()["knowledgeBases"] == ["kb-new"]
    assert len(configured_runtime.calls) == 1
    assert configured_runtime.scope_resolver.validation_calls


@pytest.mark.protected_behavior("security-0268")
async def test_runtime_refresh_rejects_changed_tenant_mapping(configured_runtime):
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        assert exchanged.status_code == 200, exchanged.text
        _replace_provider("tenant_mapping", "fake", _FakeTenantMappingProvider("moved_runtime_tenant"))
        refreshed = await client.post(
            "/api/v1/auth/runtime/refresh",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )

    assert refreshed.status_code == 401
    assert refreshed.json() == {"detail": "Runtime session tenant authority changed."}


@pytest.mark.protected_behavior("security-0277")
@pytest.mark.parametrize(
    ("replacement_provider", "expected_status", "expected_detail"),
    [
        (
            _FakeTenantMappingProvider(unavailable=True),
            503,
            "Runtime tenant mapping is temporarily unavailable.",
        ),
        (
            _FakeTenantMappingProvider(generic_failure=True),
            503,
            "Runtime tenant mapping is temporarily unavailable.",
        ),
        (
            _FakeTenantMappingProvider(missing=True),
            401,
            "Runtime session tenant authority is unavailable.",
        ),
    ],
)
async def test_scoped_refresh_requires_current_tenant_mapping_authority(
    configured_runtime,
    caplog,
    replacement_provider: _FakeTenantMappingProvider,
    expected_status: int,
    expected_detail: str,
):
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        assert exchanged.status_code == 200, exchanged.text
        _replace_provider("tenant_mapping", "fake", replacement_provider)
        refreshed = await client.post(
            "/api/v1/auth/runtime/refresh",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )

    _assert_runtime_session_failure(refreshed, expected_status, expected_detail, caplog)


@pytest.mark.protected_behavior("security-0281")
@pytest.mark.parametrize(
    ("replacement_provider", "expected_status", "expected_detail"),
    [
        (
            _FakeTenantMappingProvider(generic_failure=True),
            503,
            "Runtime tenant mapping is temporarily unavailable.",
        ),
        (
            _FakeTenantMappingProvider(missing=True),
            401,
            "Runtime session tenant authority is unavailable.",
        ),
    ],
)
async def test_tenant_level_refresh_requires_current_mapping_authority(
    configured_runtime,
    caplog,
    replacement_provider: _FakeTenantMappingProvider,
    expected_status: int,
    expected_detail: str,
):
    configured_runtime.assert_scope = False
    _replace_provider("scope_resolver", "fake", _FakeScopeResolver(fail=True))
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        assert exchanged.status_code == 200, exchanged.text
        assert exchanged.json()["scopedContext"]["scopePath"] == []
        _replace_provider("tenant_mapping", "fake", replacement_provider)
        refreshed = await client.post(
            "/api/v1/auth/runtime/refresh",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )

    _assert_runtime_session_failure(refreshed, expected_status, expected_detail, caplog)


@pytest.mark.protected_behavior("security-0282")
async def test_tenant_level_refresh_supports_builtin_noop_tenant_mapper(configured_runtime, monkeypatch):
    configured_runtime.assert_scope = False
    configured_runtime.tenant_name = "runtime_tenant"
    _replace_provider("scope_resolver", "fake", _FakeScopeResolver(fail=True))
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "default")
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        assert exchanged.status_code == 200, exchanged.text
        refreshed = await client.post(
            "/api/v1/auth/runtime/refresh",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )

    assert exchanged.json()["scopedContext"]["scopePath"] == []
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["tenant"] == "runtime_tenant"
    assert refreshed.json()["scopedContext"]["scopePath"] == []


@pytest.mark.protected_behavior("security-0267")
async def test_runtime_refresh_rejects_an_invalid_persisted_scope_leaf(configured_runtime):
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        assert exchanged.status_code == 200, exchanged.text
        claims = jwt.decode(exchanged.json()["accessToken"], options={"verify_signature": False})
        snapshot = configured_runtime.snapshot_service.snapshots[uuid.UUID(claims["snapshot_id"])]
        del snapshot.context_document["runtime"]["scopePath"][-1]["scopeId"]
        refreshed = await client.post(
            "/api/v1/auth/runtime/refresh",
            headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"},
        )

    assert refreshed.status_code == 401
    assert refreshed.json() == {"detail": "Runtime session scope authority is stale or invalid."}


@pytest.mark.protected_behavior("security-0276")
@pytest.mark.parametrize(
    ("provider_name", "expected_status", "expected_detail"),
    [
        ("fake-failure", 503, "Runtime tenant mapping is temporarily unavailable."),
        ("missing-provider", 503, "Runtime tenant mapping is temporarily unavailable."),
        ("missing-mapping", 401, "Runtime session tenant authority is unavailable."),
    ],
)
async def test_scoped_exchange_fails_closed_without_current_tenant_mapping_authority(
    configured_runtime,
    caplog,
    monkeypatch,
    provider_name: str,
    expected_status: int,
    expected_detail: str,
):
    configured_runtime.tenant_name = "runtime_tenant"
    if provider_name == "fake-failure":
        _replace_provider("tenant_mapping", "fake", _FakeTenantMappingProvider(generic_failure=True))
    elif provider_name == "missing-mapping":
        _replace_provider("tenant_mapping", "fake", _FakeTenantMappingProvider(missing=True))
    else:
        monkeypatch.setattr(config_settings.settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "missing-mapper")
    app = _test_app(_FakeEffectiveConfigService())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={"token": "external-runtime-token"},
        )

    _assert_runtime_session_failure(response, expected_status, expected_detail, caplog)


@pytest.mark.protected_behavior("security-0259")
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
    app = _test_app(effective_service, configured_runtime.snapshot_service)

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
    expected_effective_bindings = [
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
    assert detail["effectiveResourceBindings"] == expected_effective_bindings
    assert detail["governedResourceTypes"] == ["knowledge_base", "skill"]
    assert chat_probe.status_code == 200, chat_probe.text
    assert chat_probe.json() == {
        "knowledgeBases": [],
        "skills": ["skill-from-config"],
        "artifacts": ["artifact-from-config"],
    }


@pytest.mark.protected_behavior("security-0260")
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
    app = _test_app(effective_service, configured_runtime.snapshot_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={"token": "external-runtime-token"},
        )

    assert response.status_code == 200, response.text
    detail = response.json()["scopedContext"]["effectiveConfigDetail"]
    assert detail["effectiveResourceBindings"] == []
    assert detail["governedResourceTypes"] == ["knowledge_base"]


@pytest.mark.protected_behavior("security-0262")
async def test_runtime_exchange_rejects_requested_scope_that_differs_from_authenticated_assertion(
    configured_runtime,
    caplog,
):
    app = _test_app(_FakeEffectiveConfigService(), configured_runtime.snapshot_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={
                "token": "external-runtime-token",
                "scope": {"scopeType": "account", "scopeId": "sibling-account"},
            },
        )

    _assert_runtime_session_failure(
        response, 403, "Requested runtime scope does not match authenticated scope.", caplog
    )


@pytest.mark.protected_behavior("security-0261")
async def test_runtime_exchange_rejects_invalid_effective_settings(configured_runtime, caplog):
    effective_service = _FakeEffectiveConfigService({"settings": {"general": {"showReasoning": "yes"}}})
    app = _test_app(effective_service, configured_runtime.snapshot_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={"token": "external-runtime-token"},
        )

    _assert_runtime_session_failure(response, 500, "Runtime effective config violates the settings contract.", caplog)


@pytest.mark.protected_behavior("security-0258")
async def test_runtime_exchange_migrates_legacy_scoped_show_reasoning_override(configured_runtime):
    effective_service = _FakeEffectiveConfigService(
        {
            "features": {"runtimeScoped": True},
            "general": {"show_reasoning": False},
            "settings": {"general": {"followUpEnabled": False}},
        }
    )
    app = _test_app(effective_service, configured_runtime.snapshot_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={"token": "external-runtime-token"},
        )

    assert response.status_code == 200, response.text
    assert response.json()["scopedContext"]["effectiveConfig"] == {
        "features": {"runtimeScoped": True},
        "settings": {
            "general": {
                "followUpEnabled": False,
                "showReasoning": False,
            },
        },
    }


@pytest.mark.protected_behavior("security-0256")
async def test_runtime_exchange_falls_back_to_tenant_session_when_scope_resolution_fails(
    configured_runtime,
):
    configured_runtime.assert_scope = False
    _replace_provider("scope_resolver", "fake", _FakeScopeResolver(fail=True))
    effective_service = _FakeEffectiveConfigService()
    app = _test_app(effective_service, configured_runtime.snapshot_service)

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


@pytest.mark.protected_behavior("security-0264")
async def test_runtime_exchange_rejects_requested_scope_when_resolution_fails(configured_runtime, caplog):
    _replace_provider("scope_resolver", "fake", _FakeScopeResolver(fail=True))
    effective_service = _FakeEffectiveConfigService()
    app = _test_app(effective_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={
                "token": "external-runtime-token",
                "scope": {"provider": "fake", "scopeType": "account", "scopeId": "demo-account"},
            },
        )

    _assert_runtime_session_failure(response, 503, "Runtime scoped identity could not be resolved.", caplog)
    assert effective_service.calls == []


@pytest.mark.protected_behavior("security-0263")
async def test_runtime_exchange_rejects_requested_scope_when_canonical_validation_fails(
    configured_runtime,
    caplog,
):
    configured_runtime.assert_scope = False
    _replace_provider("scope_resolver", "fake", _FakeScopeResolver(reject_validation=True))
    effective_service = _FakeEffectiveConfigService()
    app = _test_app(effective_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            json={
                "token": "external-runtime-token",
                "scope": {"provider": "fake", "scopeType": "account", "scopeId": "demo-account"},
            },
        )

    _assert_runtime_session_failure(response, 400, "Runtime scope path is invalid.", caplog)
    assert configured_runtime.snapshot_service.snapshots == {}
    assert effective_service.calls == []


@pytest.mark.protected_behavior("security-0255")
async def test_runtime_exchange_fails_closed_when_budget_provider_is_unavailable(configured_runtime, caplog):
    snapshot = snapshot_budget_contributions()

    async def unavailable_budget_provider(**_kwargs):
        raise RuntimeError("budget directory unavailable")

    register_budget_primary_context_provider(unavailable_budget_provider)
    effective_service = _FakeEffectiveConfigService()
    app = _test_app(effective_service)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/v1/auth/runtime/exchange",
                json={"token": "external-runtime-token"},
            )
    finally:
        restore_budget_contributions(snapshot)

    _assert_runtime_session_failure(response, 503, "Runtime budget context could not be resolved.", caplog)


@pytest.mark.protected_behavior("security-0253")
async def test_runtime_exchange_accepts_authorization_bearer_token(configured_runtime):
    effective_service = _FakeEffectiveConfigService()
    app = _test_app(effective_service, configured_runtime.snapshot_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange",
            headers={"Authorization": "Bearer external-runtime-token"},
        )

    assert response.status_code == 200, response.text
    assert response.json()["tenant"] == "runtime_tenant"
    assert configured_runtime.calls[0]["token"] == "external-runtime-token"


@pytest.mark.protected_behavior("security-0254")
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

    Providers own their vocabulary; the runtime snapshot carries exactly the
    metadata keys a provider declares for runtime use and interprets none of them.
    """

    @staticmethod
    def _principal(**overrides: object) -> AuthPrincipal:
        defaults: dict[str, object] = {
            "provider": "fake",
            "issuer": "https://issuer.example",
            "subject": "user-1",
            "metadata": {"alpha": "a", "beta": "b", "secret": "must-not-leak"},
            "runtime_metadata_keys": ("alpha", "beta"),
        }
        defaults.update(overrides)
        return AuthPrincipal(**defaults)  # type: ignore[arg-type]

    @pytest.mark.protected_behavior("security-0248")
    def test_forwards_only_the_keys_the_provider_declares(self) -> None:
        result = runtime_sessions._runtime_principal_metadata(self._principal())

        assert result == {"alpha": "a", "beta": "b"}

    @pytest.mark.protected_behavior("security-0246")
    def test_a_provider_declaring_nothing_exposes_nothing(self) -> None:
        result = runtime_sessions._runtime_principal_metadata(self._principal(runtime_metadata_keys=()))

        assert result == {}

    @pytest.mark.protected_behavior("security-0247")
    def test_declared_but_absent_keys_are_skipped(self) -> None:
        result = runtime_sessions._runtime_principal_metadata(
            self._principal(runtime_metadata_keys=("alpha", "never_set"))
        )

        assert result == {"alpha": "a"}


@pytest.mark.protected_behavior("security-0251")
@pytest.mark.parametrize("grants", [("agentflow:conversations",), ()])
async def test_machine_exchange_preserves_grants_and_forbids_refresh(configured_runtime, monkeypatch, grants, caplog):
    original = configured_runtime.authenticate

    async def authenticate(**kwargs):
        principal = await original(**kwargs)
        return principal.model_copy(update={"principal_type": "service", "scopes": grants})

    monkeypatch.setattr(configured_runtime, "authenticate", authenticate)
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_RUNTIME_SESSION_SCOPES", "agentflow:*")
    app = _test_app(_FakeEffectiveConfigService())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        if not grants:
            _assert_runtime_session_failure(
                exchanged,
                403,
                "Machine sessions require explicit nonempty capability grants without whitespace.",
                caplog,
            )
            assert len(configured_runtime.snapshot_service.snapshots) == 0
            return
        assert exchanged.status_code == 200, exchanged.text
        payload = exchanged.json()
        assert payload["scope"] == "agentflow:conversations"
        assert payload["capabilities"] == {
            "canManageTenant": False,
            "canManageBranding": False,
            "canManageAgentIdentity": False,
            "canChat": False,
            "canUseConversations": True,
        }
        claims = jwt.decode(payload["accessToken"], options={"verify_signature": False})
        assert claims["exp"] - claims["iat"] == 300
        headers = {"Authorization": f"Bearer {payload['accessToken']}"}
        probe = await client.get("/api/v1/probe", headers=headers)
        assert probe.status_code == 200
        refreshed = await client.post("/api/v1/auth/runtime/refresh", headers=headers)
        assert refreshed.status_code == 403
        assert refreshed.json() == {"detail": "Machine runtime sessions require external re-exchange."}
        assert len(configured_runtime.snapshot_service.snapshots) == 1


@pytest.mark.protected_behavior("security-0252")
@pytest.mark.parametrize("principal_type", ["machine", "service"])
async def test_machine_exchange_requires_active_partitioning(configured_runtime, monkeypatch, principal_type, caplog):
    from unittest.mock import Mock

    original = configured_runtime.authenticate

    async def authenticate(**kwargs):
        principal = await original(**kwargs)
        return principal.model_copy(update={"principal_type": principal_type, "scopes": ("agentflow:agent:chat",)})

    monkeypatch.setattr(configured_runtime, "authenticate", authenticate)
    monkeypatch.setattr(config_settings.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", False)
    encode = Mock(side_effect=AssertionError("must not sign"))
    monkeypatch.setattr(runtime_sessions.jwt, "encode", encode)
    async with AsyncClient(
        transport=ASGITransport(app=_test_app(_FakeEffectiveConfigService())), base_url="http://test"
    ) as client:
        response = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
    _assert_runtime_session_failure(
        response, 503, "Machine sessions require active scope partition enforcement.", caplog
    )
    assert configured_runtime.snapshot_service.snapshots == {}
    encode.assert_not_called()


@pytest.mark.protected_behavior("security-0279")
def test_session_serialization_and_browser_adapter_exclude_server_authority():
    import json

    from agentflow_core.extensions import RuntimeSessionResult

    public = {"tenant": "runtime_tenant", "scopePath": [], "effectiveConfig": {}, "warnings": []}
    private = {key: {"secret": "server-only"} for key in ("principal", "budgetContext", "tenantMapping", "metadata")}
    result = RuntimeSessionResult(
        accessToken="issued-token",
        expiresAt=123,
        scope="agentflow:conversations",
        tenant="runtime_tenant",
        accountId=None,
        server_scoped_context={**public, **private},
        sessionFamily=uuid.uuid4(),
    )
    assert result.server_scoped_context == {**public, **private}
    serialized = result.model_dump(mode="json")
    assert serialized["scopedContext"] == public
    assert "server_scoped_context" not in serialized
    assert json.loads(result.model_dump_json()) == serialized
    response = runtime_auth._exchange_response(result).model_dump(mode="json")
    assert response == {
        **serialized,
        "authenticated": True,
        "tokenType": "Bearer",
        "capabilities": {
            "canManageTenant": False,
            "canManageBranding": False,
            "canManageAgentIdentity": False,
            "canChat": False,
            "canUseConversations": True,
        },
    }


@pytest.mark.protected_behavior("security-0250")
@pytest.mark.parametrize("grants", [("agentflow:agent:chat",), ("agentflow:conversations",)])
async def test_machine_chat_approval_authority_matches_legacy(configured_runtime, monkeypatch, grants):
    from fastapi import HTTPException
    from starlette.requests import Request

    from agentflow_core.app.agent_tool_preflight import _bind_tool_approval_policies
    from agentflow_core.app.endpoints.principal_guards import require_user_or_scoped_machine_principal_any
    from agentflow_core.approval_config import ApprovalConfig
    from agentflow_core.context.tool_context import (
        apply_tool_approval_policy,
        get_tool_approval_policy,
        set_tool_approval_policies,
    )

    original = configured_runtime.authenticate

    async def authenticate(**kwargs):
        principal = await original(**kwargs)
        return principal.model_copy(update={"principal_type": "machine", "scopes": grants})

    monkeypatch.setattr(configured_runtime, "authenticate", authenticate)
    async with AsyncClient(
        transport=ASGITransport(app=_test_app(_FakeEffectiveConfigService())), base_url="http://test"
    ) as client:
        response = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
    assert response.status_code == 200
    token = response.json()["accessToken"]
    runtime = await auth_runtime_session._build_runtime_session_principal(
        await auth_verifiers._verify_runtime_session_token(token),
    )
    legacy = await auth_principals._get_machine_principal(
        Request({"type": "http", "headers": []}),
        "verified-token",
        claims={
            "sub": "client@clients",
            "iss": "https://issuer.example",
            "tenant": "runtime_tenant",
            "scope": " ".join(grants),
        },
    )
    try:
        for principal in (legacy, runtime):
            set_tool_approval_policies(None)
            if grants == ("agentflow:conversations",):
                with pytest.raises(HTTPException) as caught:
                    require_user_or_scoped_machine_principal_any(
                        principal, required_scopes=("agentflow:agent:chat",), detail="chat denied"
                    )
                assert caught.value.status_code == 403
                assert caught.value.detail == "chat denied"
                continue
            require_user_or_scoped_machine_principal_any(
                principal, required_scopes=("agentflow:agent:chat",), detail="chat denied"
            )
            # String policy does not consult the catalog; this is the existing consumer contract.
            assert (
                _bind_tool_approval_policies(
                    None,
                    BaseAgentRequest(message="Run tool", message_id=str(uuid.uuid4()), tool_approval_policies="never"),
                    principal,
                    set(),
                )
                == "never"
            )
            assert (
                apply_tool_approval_policy(
                    "enabled_tool",
                    ApprovalConfig(enabled=True),
                    policy=get_tool_approval_policy("enabled_tool"),
                    declared_approval_config=ApprovalConfig(enabled=True),
                )
                is None
            )
    finally:
        set_tool_approval_policies(None)


@pytest.mark.protected_behavior("security-0249")
@pytest.mark.parametrize("principal_type", ["user", "machine"])
@pytest.mark.parametrize("account_override", [False, True])
@pytest.mark.parametrize("selected_account", ["account", "sibling"])
async def test_inherited_agent_policy_reaches_runtime_catalog_and_direct_chat(
    configured_runtime, monkeypatch, principal_type, account_override, selected_account
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agentflow_core.app import agent_start_service as execution, sub_agent_start_service as direct_runs
    from agentflow_core.app.endpoints import agents, direct_runs as direct_run_routes
    from agentflow_core.execution_contract import ExecutionType
    from agentflow_core.scoping.scoped_config_effective_service import ScopedConfigEffectiveService

    agent_id = "715e1fe7-8543-42b1-b620-3f6001bcbb37"
    product = ScopeRef(provider="fake", scope_type="product", scope_id="product")
    hq = ScopeRef(provider="fake", scope_type="hq", scope_id="hq")
    account = ScopeRef(provider="fake", scope_type="account", scope_id=selected_account)
    path = ScopePath(
        segments=(
            ScopeOption(ref=product, display_name="Product"),
            ScopeOption(ref=hq, display_name="HQ", parent_ref=product),
            ScopeOption(ref=account, display_name="Account", parent_ref=hq),
        )
    )
    bindings = [
        _resource_binding(
            binding_id="hq-disable",
            scope_type="hq",
            scope_id="hq",
            resource_type="sub_agent",
            resource_id=agent_id,
            binding_action="remove",
        )
    ]
    if account_override:
        bindings.append(
            _resource_binding(
                binding_id="account-enable",
                scope_type="account",
                scope_id="account",
                resource_type="sub_agent",
                resource_id=agent_id,
                binding_action="add",
            )
        )
    service = ScopedConfigEffectiveService(
        override_service=SimpleNamespace(list_overrides_for_path=AsyncMock(return_value=[])),
        resource_binding_service=SimpleNamespace(
            list_bindings_for_path=AsyncMock(
                side_effect=lambda **kwargs: [
                    binding
                    for binding in bindings
                    if any(
                        ref.scope_type == binding.scope_type and ref.scope_id == binding.scope_id
                        for ref in kwargs["path"]
                    )
                ]
            )
        ),
    )
    monkeypatch.setattr(configured_runtime.scope_resolver, "resolve_validated_scope_path", AsyncMock(return_value=path))
    principal = AuthPrincipal(
        provider="fake",
        issuer="https://issuer.example",
        subject=f"{principal_type}-parity",
        principal_type=principal_type,
        tenant_name="runtime_tenant",
        scopes=("agentflow:agent:chat",),
        asserted_scope=path,
    )
    effective, budget = await runtime_sessions.prepare_runtime_context(
        principal=principal,
        tenant_name="runtime_tenant",
        scope_path=path,
        effective_service=service,
    )
    context = runtime_sessions.build_runtime_scoped_context(
        principal=principal,
        tenant_name="runtime_tenant",
        mapping=None,
        scope_path=path,
        effective_config=effective,
        budget_context=budget,
        warnings=[],
    )
    session = await runtime_sessions.issue_runtime_session(
        principal=principal,
        tenant_name="runtime_tenant",
        scoped_context=context,
    )
    agent = SimpleNamespace(
        id=agent_id,
        _db_agent_id=agent_id,
        name="GymStudioReport",
        label="Gym Studio Report",
        role=ExecutionType.SUB_AGENT,
        config=SimpleNamespace(available=True),
        to_dict=lambda: {"name": "GymStudioReport", "role": "sub_agent"},
    )
    agent.with_runtime_tool_catalog = AsyncMock(return_value=agent)
    registry = object()
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(
        agents,
        "list_agent_catalog",
        AsyncMock(return_value=[(agent, {"id": agent_id, **agent.to_dict(), "parent_ids": []})]),
    )
    parent_id = "b5f1b616-12ec-4f92-9b06-03e83a0f3a41"
    parent = SimpleNamespace(
        _db_agent_id=parent_id, name="ParentAgent", role=ExecutionType.AGENT, config=SimpleNamespace(available=True)
    )
    parent.with_runtime_tool_catalog = AsyncMock(return_value=parent)
    load_agent = AsyncMock(side_effect=lambda target_id: parent if target_id == parent_id else agent)
    monkeypatch.setattr(execution, "get_agent_by_id", load_agent)
    monkeypatch.setattr(direct_run_routes, "get_agent_by_id", load_agent)
    monkeypatch.setattr(execution, "load_user_settings", AsyncMock(return_value=user_settings_fixture()))
    monkeypatch.setattr(request_context, "is_tenant_admin_principal", AsyncMock(return_value=False))
    app = _test_app(_FakeEffectiveConfigService())
    _mount_agent_catalog(app)
    app.include_router(execution_routes.router, prefix="/api/v1")
    monkeypatch.setattr(direct_runs, "require_sub_agent", AsyncMock(return_value=agent))
    # Sentinels on the public collaborators behind request-lock admission and
    # conversation resolution: a denied agent must reach neither.
    acquire = AsyncMock()
    monkeypatch.setattr(execution, "try_acquire_request_lock", acquire)
    resolve_conversation = AsyncMock()
    monkeypatch.setattr(execution, "resolve_or_create_conversation", resolve_conversation)
    monkeypatch.setattr(direct_runs, "resolve_or_create_conversation", resolve_conversation)
    execute = AsyncMock(side_effect=AssertionError("denied agent must not execute"))
    agent.run = execute

    @app.post("/api/v1/admission/{target_id}")
    async def admission(target_id: str, current_user=Depends(get_current_principal)):
        # Exercise the exact shared chat/direct-subagent admission, stopping before paid execution.
        await execution.init_authenticated_request(
            current_user=current_user,
            credentials=None,
            agent_id=target_id,
        )
        return {"admitted": True}

    @app.post("/api/v1/delegated")
    async def delegated(current_user=Depends(get_current_principal)):
        from unittest.mock import Mock

        from fastapi import HTTPException

        from agentflow_core.agents.tool_executor import ToolExecutor
        from agentflow_core.tools.tool import Tool
        from agentflow_core.tools.tool_manager import ToolManager

        target = Mock(spec=Tool)
        target.id = agent_id
        target.name = agent.name
        target.role = ExecutionType.SUB_AGENT
        target.config = SimpleNamespace(available=True)
        manager = ToolManager("MainAgent")
        manager.register_tool(target)
        executor = ToolExecutor(tool_manager=manager, memory_manager=SimpleNamespace(), agent_name="MainAgent")
        try:
            executor._resolve_tool_call_for_execution(tool_name=target.name)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        target.run.assert_not_called()
        return {"admitted": True}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        headers = {"Authorization": f"Bearer {session.accessToken}"}
        catalog = await client.get("/api/v1/agents", headers=headers)
        admitted = await client.post(f"/api/v1/admission/{agent_id}", headers=headers)
        allowed = account_override and selected_account == "account"
        delegated_result = await client.post("/api/v1/delegated", headers=headers)
        assert delegated_result.status_code == (200 if allowed else 403), delegated_result.text
        if not allowed:
            for route in (
                f"agents/{agent_id}/chat",
                f"agents/{agent_id}/prewarm",
                f"agents/{agent_id}/tools/tool/run",
                f"agents/{agent_id}/sub-agents/{agent_id}/run",
            ):
                denied = await client.post(
                    f"/api/v1/{route}",
                    json={"message": "test", "stream": False, "message_id": str(uuid.uuid4())}
                    if "/tools/" not in route
                    else {"arguments": {}},
                    headers=headers,
                )
                assert denied.status_code == 404, (route, denied.text)
                assert _error_message(denied) == f"Agent with ID '{agent_id}' not found"
            denied_child = await client.post(
                f"/api/v1/agents/{parent_id}/sub-agents/{agent_id}/run",
                json={"message": "test", "message_id": str(uuid.uuid4()), "stream": False},
                headers=headers,
            )
            assert denied_child.status_code == 404, denied_child.text
            assert _error_message(denied_child) == f"Sub-agent '{agent_id}' not found"
            acquire.assert_not_awaited()
            resolve_conversation.assert_not_awaited()
        bypass = await client.get("/api/v1/agents?include_unavailable=true", headers=headers)
        assert bypass.status_code == 403
    execute.assert_not_called()
    assert catalog.status_code == 200, catalog.text
    assert [item["id"] for item in catalog.json()] == ([agent_id] if allowed else [])
    assert admitted.status_code == (200 if allowed else 404), admitted.text


@pytest.mark.protected_behavior("security-0278")
@pytest.mark.parametrize(
    "damage", ["empty_path", "mixed_providers", "missing_detail", "missing_decisions", "invalid_decisions"]
)
async def test_scoped_snapshot_cannot_lose_policy_and_become_unscoped(configured_runtime, damage):
    app = _test_app(_FakeEffectiveConfigService())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exchanged = await client.post("/api/v1/auth/runtime/exchange", json={"token": "external-runtime-token"})
        assert exchanged.status_code == 200
        claims = jwt.decode(exchanged.json()["accessToken"], options={"verify_signature": False})
        runtime = configured_runtime.snapshot_service.snapshots[uuid.UUID(claims["snapshot_id"])].context_document[
            "runtime"
        ]
        if damage == "empty_path":
            runtime["scopePath"] = []
        elif damage == "mixed_providers":
            runtime["scopePath"][0]["provider"] = "forged"
        elif damage == "missing_detail":
            runtime.pop("effectiveConfigDetail")
        elif damage == "missing_decisions":
            runtime["effectiveConfigDetail"].pop("resourceDecisions")
        else:
            runtime["effectiveConfigDetail"]["resourceDecisions"] = [{"enabled": False}]
        denied = await client.get(
            "/api/v1/probe", headers={"Authorization": f"Bearer {exchanged.json()['accessToken']}"}
        )
    assert denied.status_code == 401, denied.text


@pytest.mark.parametrize(
    "failure,status",
    [
        (ConnectionError("identity provider unreachable"), 503),
        (PluginProviderUnavailableError("identity provider offline"), 503),
        (RuntimeError("assertion was revoked"), 401),
        (ValueError("assertion signature mismatch"), 401),
    ],
    ids=["outage", "provider-unavailable", "runtime-rejection", "rejection"],
)
async def test_runtime_exchange_outage_is_retryable_and_rejection_is_unauthorized(
    configured_runtime, monkeypatch, failure, status
):
    async def failing_authenticate(**_kwargs):
        raise failure

    monkeypatch.setattr(configured_runtime, "authenticate", failing_authenticate)
    app = _test_app(_FakeEffectiveConfigService(), configured_runtime.snapshot_service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/auth/runtime/exchange", headers={"Authorization": "Bearer external-runtime-token"}
        )

    assert response.status_code == status, response.text
    assert response.json()["detail"] == "Runtime authentication failed."


class _MemberDirectory:
    scope_levels = (
        ScopeLevel("region", "Region", can_enter=False),
        ScopeLevel("plant", "Plant", parent="region", can_enter=True),
    )
    region = ScopeOption(ref=ScopeRef(provider="fake", scope_type="region", scope_id="eu"), display_name="Europe")
    lyon = ScopeOption(
        ref=ScopeRef(provider="fake", scope_type="plant", scope_id="lyon"),
        display_name="Lyon",
        parent_ref=region.ref,
        metadata={"admin": "private"},
    )
    austin = ScopeOption(
        ref=ScopeRef(provider="fake", scope_type="plant", scope_id="austin"),
        display_name="Austin",
        parent_ref=region.ref,
    )
    ana = AuthPrincipal(provider="fake", issuer="https://issuer.example", subject="ana", tenant_name="northwind")
    options = (lyon,)
    calls = 0
    verifications = 0

    async def list_tenant_access(self, *, token):
        self.verifications += 1
        if token == "offline":
            raise RuntimeError("private")
        if token == "none":
            return ()
        if token == "broken":
            return ({"tenant": "other"},)
        if token == "multi":
            return (
                TenantAccess(principal=self.ana, role="member"),
                TenantAccess(principal=self.ana.model_copy(update={"tenant_name": "another"}), role="admin"),
            )
        if token == "ana":
            return (TenantAccess(principal=self.ana, role="member"),)
        return None

    async def list_scope_options(self, *, principal, parent):
        self.calls += 1
        assert principal == self.ana and get_current_tenant() == "northwind"
        if parent is None:
            return (self.region,)
        return self.options if parent == self.region.ref else ()

    async def authenticate(self, *, token, headers, metadata):
        if token == "ana" and headers.get("x-agentflow-tenant") == "northwind":
            return self.ana
        return None

    async def resolve_tenant_mapping(self, *, principal, scope):
        return TenantMapping(provider="fake", scope=scope, tenant_name=principal.tenant_name)

    async def resolve_validated_scope_path(self, *, principal, path):
        if (
            principal.subject != "ana"
            or principal.tenant_name != "northwind"
            or path != (self.region.ref, self.lyon.ref)
        ):
            raise ValueError("Not allowed")
        return ScopePath(segments=(self.region, self.lyon))

    async def resolve_scope_path(self, *, principal, scope):
        if principal == self.ana and scope == self.lyon.ref:
            return ScopePath(segments=(self.region, self.lyon))
        return None


@pytest.fixture
async def member_client(configured_runtime, monkeypatch):
    provider = _MemberDirectory()
    for kind in ("admin_auth", "runtime_auth", "scope_directory", "scope_resolver", "tenant_mapping"):
        _replace_provider(kind, "fake", provider)
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", "fake")
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER", "fake")
    app = _test_app(_FakeEffectiveConfigService())
    app.include_router(member_access.router, prefix="/api/v1")
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test/api/v1/",
        headers={"authorization": "Bearer ana", "x-agentflow-tenant": "northwind"},
    ) as client:
        yield client, provider


async def test_member_discovery_exchange(member_client):
    client, directory = member_client
    tenants = await client.get("tenants?tenant=other", headers={"x-agentflow-tenant": "other", "snc-tenant": "other"})
    assert tenants.status_code == 200 and tenants.json() == {
        "items": [{"tenant": "northwind", "role": "member"}],
        "next_cursor": None,
    }
    assert tenants.headers["cache-control"] == "no-store"
    denied = await client.get("scopes", headers={"x-agentflow-tenant": "other"})
    assert denied.status_code == 403 and denied.json()["code"] == "discovery_no_access"
    assert directory.calls == 0
    root = await client.get("scopes")
    assert root.status_code == 200
    assert [(level["id"], level["can_enter"]) for level in root.json()["levels"]] == [
        ("region", False),
        ("plant", True),
    ]
    assert root.json()["items"] == [directory.region.model_dump(exclude={"metadata"})]
    path = "scopes?parent_type=region&parent_id="
    assert (await client.get(path + "us")).json()["items"] == []
    plants = await client.get(path + "eu")
    assert plants.headers["cache-control"] == "no-store"
    assert plants.json()["items"] == [directory.lyon.model_dump(exclude={"metadata"})]
    exchange = "auth/runtime/exchange"
    session = await client.post(exchange, json={"scope": plants.json()["items"][0]["ref"]})
    assert session.status_code == 200, session.text
    assert session.json()["tenant"] == "northwind"
    probe = await client.get("probe", headers={"authorization": "Bearer " + session.json()["accessToken"]})
    assert probe.status_code == 200, probe.text
    assert probe.json()["accountId"] == "lyon"
    directory.options = (directory.austin,)
    wrong = (await client.get(path + "eu")).json()["items"][0]
    assert wrong["display_name"] == "Austin"
    rejected = await client.post(exchange, json={"scope": wrong["ref"]})
    assert rejected.status_code == 503 and "accessToken" not in rejected.json()


async def test_member_access_outcomes(member_client, monkeypatch):
    client, directory = member_client
    for route in ("tenants", "scopes"):
        unsigned = client.build_request("GET", route)
        del unsigned.headers["authorization"]
        response = await client.send(unsigned)
        assert response.status_code == 401 and response.json()["code"] == "discovery_signed_out"
        assert response.headers["cache-control"] == "no-store"
    for token, status, body in [
        ("none", 200, {"items": [], "next_cursor": None}),
        ("invalid", 401, "discovery_signed_out"),
        ("offline", 503, "discovery_unavailable"),
        ("broken", 503, "discovery_unavailable"),
    ]:
        response = await client.get("tenants", headers={"authorization": "Bearer " + token})
        assert response.status_code == status
        assert (response.json() if status == 200 else response.json()["code"]) == body
        assert response.headers["cache-control"] == "no-store"
    headers = {"authorization": "Bearer multi"}
    first = await client.get("tenants?limit=1", headers=headers)
    assert first.json() == {"items": [{"tenant": "another", "role": "admin"}], "next_cursor": 1}
    last = await client.get("tenants?cursor=1", headers=headers)
    assert last.json() == {"items": [{"tenant": "northwind", "role": "member"}], "next_cursor": None}
    for levels in (({"id": "region", "can_enter": True},), (ScopeLevel("region", "Region"), directory.scope_levels[1])):
        directory.scope_levels = levels
        response = await client.get("scopes")
        assert response.status_code == 501 and response.json()["code"] == "discovery_not_supported"
    assert directory.calls == 0
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", "default")
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER", "default")
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_AUTH_DEFAULT_TENANT", "northwind")
    for route in ("tenants", "scopes"):
        response = await client.get(route)
        assert response.status_code == 501 and response.json()["code"] == "discovery_not_supported"


async def test_member_scope_batch_integrity(member_client):
    client, directory = member_client
    path = "scopes?parent_type=region&parent_id=eu"
    for count in (1, 501):
        directory.options = tuple(
            ScopeOption(
                ref=ScopeRef(provider="fake", scope_type="plant", scope_id=str(i)),
                display_name=str(i),
                parent_ref=directory.region.ref,
            )
            for i in range(count)
        )
        directory.calls = directory.verifications = 0
        response = await client.get(path)
        assert response.status_code == 200
        assert response.json()["truncated"] is (count > 500)
        assert [row["display_name"] for row in response.json()["items"]] == [str(i) for i in range(min(count, 500))]
        assert (directory.calls, directory.verifications) == (1, 1)
    for bad in (
        None,
        directory.options[0],
        directory.lyon.model_copy(update={"ref": directory.region.ref}),
        directory.lyon.model_copy(update={"parent_ref": directory.region.ref.model_copy(update={"scope_id": "us"})}),
        directory.region,
        directory.lyon.model_copy(update={"parent_ref": None}),
        ScopeOption(ref=ScopeRef(provider="other", scope_type="plant", scope_id="x"), display_name="other"),
        directory.lyon.model_copy(update={"ref": directory.lyon.ref.model_copy(update={"scope_type": "unknown"})}),
    ):
        directory.options = (*directory.options[:501], bad)
        response = await client.get(path)
        assert response.status_code == 503 and response.json()["code"] == "discovery_unavailable"
        assert response.headers["cache-control"] == "no-store"

    directory.region = ScopeOption(
        ref=ScopeRef(provider="other", scope_type="region", scope_id="eu"), display_name="Europe"
    )
    response = await client.get("scopes")
    assert response.status_code == 503 and response.json()["code"] == "discovery_unavailable"


@pytest.mark.parametrize("kind", ["runtime", "machine", "delegated"])
async def test_fixed_tenant_member_discovery_rejects_indirect_sign_in(member_client, monkeypatch, kind):
    from unittest.mock import AsyncMock

    from agentflow_core.identity.principal import DelegatedActor
    from tests.fixtures.principals import authenticated_principal_fixture

    client, directory = member_client
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", "default")
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_AUTH_DEFAULT_TENANT", "northwind")
    machine = authenticated_principal_fixture(user_id="service", principal_type="machine", tenant_name="northwind")
    human = authenticated_principal_fixture(user_id="ana", tenant_name="northwind")
    verified = {
        "runtime": human.model_copy(update={"token_use": "runtime_session"}),
        "machine": machine,
        "delegated": authenticated_principal_fixture(
            identity=human.identity,
            credential_identity=machine.identity,
            delegated_actor=DelegatedActor(identity=human.identity),
            tenant_name="northwind",
        ),
    }[kind]
    monkeypatch.setattr(member_access, "get_current_principal", AsyncMock(return_value=verified))
    response = await client.get("scopes")
    assert response.status_code == 403 and response.json()["code"] == "discovery_no_access"
    assert directory.calls == 0


async def test_member_discovery_selection_headers(member_client):
    client, _ = member_client
    client.headers.pop("x-agentflow-tenant")
    missing = await client.get("scopes")
    assert missing.status_code == 422 and missing.json()["code"] == "request_invalid"
    alias = await client.get("scopes", headers={"snc-tenant": "northwind"})
    assert alias.status_code == 200
    conflict = await client.get("scopes", headers={"snc-tenant": "northwind", "x-agentflow-tenant": "other"})
    assert conflict.status_code == 400 and conflict.json()["code"] == "identity_header_conflict"
    assert conflict.headers["cache-control"] == "no-store"


async def test_member_discovery_dev_sign_in(member_client, monkeypatch, dev_auth_bypass):
    client, directory = member_client
    client.headers.pop("authorization")
    client.headers.pop("x-agentflow-tenant")
    monkeypatch.setenv("DEV_TENANT_NAME", "northwind")
    for route in ("scopes", "tenants"):
        assert (await client.get(route)).status_code == 401
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", "default")
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_AUTH_DEFAULT_TENANT", None)

    async def dev_options(*, principal, parent):
        assert principal.tenant_name == get_current_tenant() == "northwind"
        return (directory.region,)

    monkeypatch.setattr(directory, "list_scope_options", dev_options)
    assert (await client.get("tenants")).status_code == 501
    assert (await client.get("scopes")).status_code == 200
    assert (await client.get("scopes", headers={"snc-tenant": "other"})).status_code == 403


async def test_member_discovery_outage_diagnostics(member_client, caplog, monkeypatch):
    from agentflow_core.plugins import ScopeDirectoryLoadingError

    client, directory = member_client

    async def loading(*, principal, parent):
        raise ScopeDirectoryLoadingError(
            "private provider message", partial_options=(directory.region,), retry_after_seconds=2.1
        )

    monkeypatch.setattr(directory, "list_scope_options", loading)
    for route, token, stage, exception in [
        ("tenants", "offline", "tenant_directory", "RuntimeError"),
        ("tenants", "broken", "invalid_response", "InvalidResponse"),
        ("scopes", "ana", "scope_directory", "ScopeDirectoryLoadingError"),
    ]:
        caplog.clear()
        response = await client.get(route, headers={"authorization": "Bearer " + token})
        assert response.status_code == 503 and response.json()["code"] == "discovery_unavailable"
        assert response.headers.get("retry-after") == ("3" if route == "scopes" else None)
        assert "private" not in response.text and "Europe" not in response.text
        warnings = [r for r in caplog.records if getattr(r, "event", None) == "member_access.unavailable"]
        [warning] = warnings
        assert warning.levelname == "WARNING" and warning.exc_info is None
        assert warning.getMessage() == "Member discovery unavailable"
        assert warning.data == {"stage": stage, "exception_type": exception}
