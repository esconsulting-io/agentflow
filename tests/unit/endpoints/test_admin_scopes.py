from __future__ import annotations

from collections.abc import AsyncIterator
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.asgi import app
from agentflow_core.app.endpoints import admin_scopes, budget, scope_management
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.app.middleware.auth.runtime_session import _validate_runtime_snapshot_scope
from agentflow_core.config import settings as config_settings
from agentflow_core.extensions import (
    ManagedScope,
    ScopeGrantChange,
    ScopeGrantList,
    ScopeLevel,
    ScopeManagement,
    ScopeManagementConflict,
    ScopeManagementDenied,
    register_scope_directory_provider,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.contracts import (
    AuthPrincipal,
    PluginProviderUnavailableError,
    ScopeDirectoryError,
    ScopeDirectoryLoadingError,
    ScopeOption,
    ScopePath,
    ScopeRef,
    TenantMapping as PluginTenantMapping,
)
from agentflow_core.plugins.registry import DEFAULT_PROVIDER_ID, ProviderKind, plugin_registry
from agentflow_core.scoping.resource_binding_writes import ScopedResourceBinding
from agentflow_core.scoping.scoped_config_override_service import (
    ScopedConfigConflictError,
    ScopedConfigOverride,
)
from agentflow_core.scoping.tenant_mapping_service import TenantMapping
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _replace_provider(kind: ProviderKind, provider_id: str, provider: object) -> None:
    providers = plugin_registry.snapshot()
    plugin_registry.restore({**providers, kind: {**providers[kind], provider_id: provider}})


class _FakeScopeDirectoryProvider:
    label = "Teams"
    description = "Team and user scopes"
    scope_levels = [
        {"id": "team", "label": "Team", "search_placeholder": "Search teams", "can_create": False},
        {"id": "user", "label": "User", "parent_level_id": "team"},
    ]

    def __init__(self) -> None:
        self.calls: list[tuple[AuthPrincipal, ScopeRef | None]] = []

    async def list_scope_options(
        self,
        *,
        principal: AuthPrincipal,
        parent: ScopeRef | None = None,
    ) -> list[ScopeOption]:
        self.calls.append((principal, parent))
        if parent is None:
            return [
                ScopeOption(
                    ref=ScopeRef(provider="teams", scope_type="team", scope_id="engineering"),
                    display_name="Engineering",
                    metadata={"option_id": "team:engineering"},
                )
            ]
        return [
            ScopeOption(
                ref=ScopeRef(provider="teams", scope_type="user", scope_id="avery"),
                display_name="Avery",
                parent_ref=parent,
                metadata={"role": "lead"},
            )
        ]


class _FakeScopeResolver:
    async def resolve_scope_path(
        self,
        *,
        principal: AuthPrincipal,
        scope: ScopeRef,
    ) -> ScopePath | None:
        if scope.scope_id == "unresolved":
            return None
        if scope.scope_type in {"hq", "account"}:
            refs = [
                ScopeRef(provider=scope.provider, scope_type="product", scope_id="product-a"),
                ScopeRef(provider=scope.provider, scope_type="hq", scope_id="hq-1"),
            ]
            if scope.scope_type == "account":
                refs.append(scope)
            else:
                refs[-1] = scope
            segments: list[ScopeOption] = []
            for index, ref in enumerate(refs):
                segments.append(
                    ScopeOption(
                        ref=ref,
                        display_name=ref.scope_id,
                        parent_ref=refs[index - 1] if index else None,
                    )
                )
            return ScopePath(segments=tuple(segments))
        return ScopePath(
            segments=(
                ScopeOption(
                    ref=ScopeRef(provider=scope.provider, scope_type="team", scope_id="engineering"),
                    display_name="Engineering",
                ),
                ScopeOption(
                    ref=scope,
                    display_name="Avery",
                    parent_ref=ScopeRef(provider=scope.provider, scope_type="team", scope_id="engineering"),
                ),
            )
        )

    async def resolve_validated_scope_path(
        self,
        *,
        principal: AuthPrincipal,
        path: tuple[ScopeRef, ...],
    ) -> ScopePath:
        resolved = await self.resolve_scope_path(principal=principal, scope=path[-1])
        assert resolved is not None
        return resolved


class _RejectingValidatedScopeResolver(_FakeScopeResolver):
    async def resolve_validated_scope_path(
        self,
        *,
        principal: AuthPrincipal,
        path: tuple[ScopeRef, ...],
    ) -> ScopePath:
        _ = (principal, path)
        raise ValueError("scope ancestry changed")


class _FakeTenantMappingProvider:
    async def resolve_tenant_mapping(
        self,
        *,
        principal: AuthPrincipal,
        scope: ScopeRef | None = None,
    ) -> PluginTenantMapping | None:
        if scope is None:
            return None
        return PluginTenantMapping(provider=scope.provider, scope=scope, tenant_name="tenant_a")


class _FakeOverrideService:
    def __init__(self) -> None:
        self.upserts: list[dict[str, Any]] = []
        self.patches: list[dict[str, Any]] = []
        self.clears: list[tuple[str, str, str]] = []

    async def get_override(self, *, provider: str, scope_type: str, scope_id: str) -> ScopedConfigOverride | None:
        if (provider, scope_type, scope_id) == ("teams", "team", "engineering"):
            return ScopedConfigOverride(
                id="override-team",
                provider=provider,
                scope_type=scope_type,
                scope_id=scope_id,
                display_name="Engineering",
                override_document={"theme": {"density": "compact"}, "enabled": True},
                created_by_user_id=canonical_test_user_id("auth0|old"),
                updated_by_user_id=canonical_test_user_id("auth0|old"),
                created_at=None,
                updated_at=None,
            )
        if (provider, scope_type, scope_id) == ("teams", "user", "avery"):
            return ScopedConfigOverride(
                id="override-user",
                provider=provider,
                scope_type=scope_type,
                scope_id=scope_id,
                display_name="Avery",
                override_document={"theme": {"accent": "green"}},
                created_by_user_id=canonical_test_user_id("auth0|old"),
                updated_by_user_id=canonical_test_user_id("auth0|old"),
                created_at=None,
                updated_at=None,
            )
        if (provider, scope_type, scope_id) == ("teams", "hq", "hq-1"):
            return ScopedConfigOverride(
                id="override-hq",
                provider=provider,
                scope_type=scope_type,
                scope_id=scope_id,
                display_name="HQ 1",
                override_document={"routing": {"queue": "hq"}, "features": {"hq_tools": True}},
                created_by_user_id=canonical_test_user_id("auth0|old"),
                updated_by_user_id=canonical_test_user_id("auth0|old"),
                created_at=None,
                updated_at=None,
            )
        if (provider, scope_type, scope_id) == ("teams", "account", "account-1"):
            return ScopedConfigOverride(
                id="override-account",
                provider=provider,
                scope_type=scope_type,
                scope_id=scope_id,
                display_name="Account 1",
                override_document={"routing": {"queue": "account"}, "features": {"account_tools": True}},
                created_by_user_id=canonical_test_user_id("auth0|old"),
                updated_by_user_id=canonical_test_user_id("auth0|old"),
                created_at=None,
                updated_at=None,
            )
        return None

    async def list_overrides_for_path(self, *, provider: str, path: tuple[ScopeRef, ...]):
        rows = []
        for scope in path:
            row = await self.get_override(provider=provider, scope_type=scope.scope_type, scope_id=scope.scope_id)
            if row is not None:
                rows.append(row)
        return rows

    async def upsert_override(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
        override_document: dict[str, Any],
        expected_lock_version: int = 0,
        display_name: str | None = None,
        user_id: str | None = None,
        request_id: str | None = None,
        reason: str = "Administrative scoped configuration update",
    ) -> ScopedConfigOverride:
        if expected_lock_version == 99:
            raise ScopedConfigConflictError("Scoped configuration changed; reload before saving")
        self.upserts.append(
            {
                "provider": provider,
                "scope_type": scope_type,
                "scope_id": scope_id,
                "override_document": override_document,
                "expected_lock_version": expected_lock_version,
                "display_name": display_name,
                "user_id": user_id,
            }
        )
        return ScopedConfigOverride(
            id="override-saved",
            provider=provider,
            scope_type=scope_type,
            scope_id=scope_id,
            display_name=display_name,
            override_document=override_document,
            created_by_user_id=user_id,
            updated_by_user_id=user_id,
            created_at=None,
            updated_at=None,
        )

    async def clear_override(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
        user_id: str | None = None,
        request_id: str | None = None,
        reason: str = "Administrative scoped configuration removal",
    ) -> bool:
        self.last_clear_audit = (user_id, request_id, reason)
        self.clears.append((provider, scope_type, scope_id))
        return True

    async def patch_override_section(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
        section: str,
        fields: dict[str, Any],
        expected_lock_version: int,
        display_name: str | None = None,
        user_id: str | None = None,
        request_id: str | None = None,
        reason: str = "Administrative scoped budget update",
    ) -> ScopedConfigOverride:
        self.last_patch_audit = (user_id, request_id, reason)
        if expected_lock_version == 99:
            raise ScopedConfigConflictError("Scoped configuration changed; reload before saving")
        self.patches.append(
            {
                "provider": provider,
                "scope_type": scope_type,
                "scope_id": scope_id,
                "section": section,
                "fields": fields,
                "expected_lock_version": expected_lock_version,
                "display_name": display_name,
                "user_id": user_id,
            }
        )
        return ScopedConfigOverride(
            id="override-budget",
            provider=provider,
            scope_type=scope_type,
            scope_id=scope_id,
            display_name=display_name,
            override_document={section: fields},
            created_by_user_id=user_id,
            updated_by_user_id=user_id,
            created_at=None,
            updated_at=None,
            lock_version=expected_lock_version + 1,
        )


class _FakeBindingService:
    def __init__(self) -> None:
        self.upserts: list[dict[str, Any]] = []
        self.deletes: list[tuple[str, str, str, str, str]] = []
        self.lists: list[dict[str, Any]] = []

    async def list_bindings(self, *, provider: str, scope_type: str, scope_id: str, **filters: Any):
        self.lists.append({"provider": provider, "scope_type": scope_type, "scope_id": scope_id, **filters})
        if (provider, scope_type, scope_id) != ("teams", "user", "avery"):
            return []
        return [
            ScopedResourceBinding(
                id="binding-user",
                provider=provider,
                scope_type=scope_type,
                scope_id=scope_id,
                resource_type="knowledge_base",
                resource_id="kb-user",
                binding_action="add",
                binding_document={},
                inheritance_policy="inherit",
                included_external_scope_ids=[],
                excluded_external_scope_ids=[],
                created_at=None,
                updated_at=None,
            )
        ]

    async def list_bindings_for_path(self, *, provider: str, path: tuple[ScopeRef, ...]):
        return [
            binding
            for scope in path
            for binding in await self.list_bindings(
                provider=provider, scope_type=scope.scope_type, scope_id=scope.scope_id
            )
        ]

    async def upsert_binding(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
        resource_type: str,
        resource_id: str,
        binding_action: str = "add",
        binding_document: dict[str, Any] | None = None,
        inheritance_policy: str = "inherit",
        included_external_scope_ids: list[str] | None = None,
        excluded_external_scope_ids: list[str] | None = None,
    ) -> ScopedResourceBinding:
        binding_action = {"replace": "override"}.get(binding_action, binding_action)
        self.upserts.append(
            {
                "provider": provider,
                "scope_type": scope_type,
                "scope_id": scope_id,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "binding_action": binding_action,
                "binding_document": binding_document or {},
                "inheritance_policy": inheritance_policy,
                "included_external_scope_ids": included_external_scope_ids or [],
                "excluded_external_scope_ids": excluded_external_scope_ids or [],
            }
        )
        return ScopedResourceBinding(
            id="binding-saved",
            provider=provider,
            scope_type=scope_type,
            scope_id=scope_id,
            resource_type=resource_type,
            resource_id=resource_id,
            binding_action=binding_action,
            binding_document=binding_document or {},
            inheritance_policy=inheritance_policy,
            included_external_scope_ids=included_external_scope_ids or [],
            excluded_external_scope_ids=excluded_external_scope_ids or [],
            created_at=None,
            updated_at=None,
        )

    async def delete_binding(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
        resource_type: str,
        resource_id: str,
    ) -> bool:
        self.deletes.append((provider, scope_type, scope_id, resource_type, resource_id))
        return True


class _FakeTenantMappingService:
    def __init__(self) -> None:
        self.upserts: list[dict[str, str | None]] = []
        self.deletes: list[tuple[str, str, str]] = []

    async def list_mappings(
        self,
        *,
        provider: str | None = None,
        external_scope_type: str | None = None,
        agentflow_tenant: str | None = None,
    ) -> list[TenantMapping]:
        return [
            TenantMapping(
                id="mapping-1",
                provider=provider or "teams",
                external_scope_type=external_scope_type or "team",
                external_scope_id="engineering",
                display_name="Engineering",
                agentflow_tenant=agentflow_tenant or "tenant_a",
                created_at=None,
                updated_at=None,
            )
        ]

    async def upsert_mapping(
        self,
        *,
        provider: str,
        external_scope_type: str,
        external_scope_id: str,
        agentflow_tenant: str,
        display_name: str | None = None,
    ) -> TenantMapping:
        self.upserts.append(
            {
                "provider": provider,
                "external_scope_type": external_scope_type,
                "external_scope_id": external_scope_id,
                "agentflow_tenant": agentflow_tenant,
                "display_name": display_name,
            }
        )
        return TenantMapping(
            id="mapping-saved",
            provider=provider,
            external_scope_type=external_scope_type,
            external_scope_id=external_scope_id,
            display_name=display_name,
            agentflow_tenant=agentflow_tenant,
            created_at=None,
            updated_at=None,
        )

    async def delete_mapping(self, *, provider: str, external_scope_type: str, external_scope_id: str) -> bool:
        self.deletes.append((provider, external_scope_type, external_scope_id))
        return True


def _admin_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|admin"),
        email="admin@example.com",
        tenant_name="tenant_a",
        name="Admin User",
        token_scopes=["agentflow:admin"],
        token_use="user_exchange",
        token_claims={"sub": canonical_test_user_id("auth0|admin")},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,route,service,operation,fields",
    [
        ("PUT", "overrides", "override_service", "upsert_override", {"override_document": {}}),
        (
            "PATCH",
            "overrides/budget",
            "override_service",
            "patch_override_section",
            {"fields": {"monthly_budget_usd": 10}, "expected_lock_version": 0},
        ),
        (
            "PUT",
            "resource-bindings",
            "binding_service",
            "upsert_binding",
            {"resource_type": "tool", "resource_id": "search"},
        ),
        (
            "PUT",
            "tenant-mappings",
            "tenant_mapping_service",
            "upsert_mapping",
            {"external_scope_type": "user", "external_scope_id": "avery", "agentflow_tenant": "tenant_a"},
        ),
        ("POST", "tenant-mappings/resolve", "tenant_mapping_service", "upsert_mapping", {"persist": True}),
    ],
)
async def test_scope_write_guard_unavailability_is_a_safe_503(
    scope_api_client: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    route: str,
    service: str,
    operation: str,
    fields: dict[str, Any],
) -> None:
    monkeypatch.setattr(
        getattr(scope_api_client, service),
        operation,
        AsyncMock(side_effect=PluginProviderUnavailableError("untrusted provider diagnostic")),
    )
    payload = {"provider_id": "teams", **fields}
    if route != "tenant-mappings":
        payload.update({"scope_type": "user", "scope_id": "avery"})
    response = await scope_api_client.client.request(method, f"/api/v1/admin/scopes/{route}", json=payload)
    assert response.status_code == 503
    assert response.json()["detail"] == "Scope reference validation is temporarily unavailable."
    assert response.json()["code"] == "scope_reference_validation_unavailable"


@pytest.fixture
async def scope_api_client(app_dependency_overrides, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SimpleNamespace]:
    monkeypatch.setattr(budget, "get_current_tenant", lambda: "tenant_a")
    registry_snapshot = plugin_registry.snapshot()
    directory_provider = _FakeScopeDirectoryProvider()
    override_service = _FakeOverrideService()
    binding_service = _FakeBindingService()
    tenant_mapping_service = _FakeTenantMappingService()

    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER", "teams")
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "teams")
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "teams")

    _replace_provider("scope_directory", "teams", directory_provider)
    _replace_provider("scope_resolver", "teams", _FakeScopeResolver())
    _replace_provider("tenant_mapping", "teams", _FakeTenantMappingProvider())

    app_dependency_overrides[get_current_principal] = _admin_user
    app_dependency_overrides[admin_scopes.get_scoped_config_override_service] = lambda: override_service
    app_dependency_overrides[admin_scopes.get_scoped_resource_binding_service] = lambda: binding_service
    app_dependency_overrides[admin_scopes.get_tenant_mapping_service] = lambda: tenant_mapping_service

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            directory_provider=directory_provider,
            override_service=override_service,
            binding_service=binding_service,
            tenant_mapping_service=tenant_mapping_service,
        )

    plugin_registry.restore(registry_snapshot)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_id", ["teams", DEFAULT_PROVIDER_ID])
async def test_provider_list_is_refused_to_a_caller_without_the_admin_permission(
    scope_api_client: SimpleNamespace, app_dependency_overrides, monkeypatch: pytest.MonkeyPatch, provider_id: str
) -> None:
    """The web app reads this refusal as "not a tenant admin", with or without a scope hierarchy."""
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER", provider_id)
    assert (await scope_api_client.client.get("/api/v1/admin/scopes/providers")).status_code == 200

    app_dependency_overrides[get_current_principal] = lambda: _admin_user().model_copy(
        update={"token_scopes": ("agentflow:invoke",)}
    )
    response = await scope_api_client.client.get("/api/v1/admin/scopes/providers")

    assert response.status_code == 403
    assert response.json()["code"] == "tenant_admin_required"


@pytest.mark.asyncio
async def test_provider_rules_follow_declarations_across_siblings(scope_api_client, monkeypatch) -> None:
    provider = scope_api_client.directory_provider
    provider.scope_levels = (
        ScopeLevel("region", label="Region", can_enter=False, can_create=True),
        ScopeLevel("plant", label="Plant", parent="region", can_enter=True, can_grant=True, can_create=False),
        ScopeLevel("office", label="Office", parent="region", can_grant=False),
        "work_site",
        SimpleNamespace(key="desk", display_name="My desk", parent_id="office", can_enter=True),
    )
    register_scope_directory_provider("places", provider)
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER", "places")
    response = await scope_api_client.client.get("/api/v1/admin/scopes/providers")
    assert response.status_code == 200
    levels = response.json()["providers"][0]["levels"]
    assert [
        (item["id"], item["label"], item["parent_level_id"], item["can_enter"], item["can_grant"], item["can_create"])
        for item in levels
    ] == [
        ("region", "Region", None, False, None, True),
        ("plant", "Plant", "region", True, True, False),
        ("office", "Office", "region", None, False, None),
        ("work_site", "Work Site", None, None, None, None),
        ("desk", "My desk", "office", None, None, None),
    ]
    assert provider.calls == []


@pytest.mark.asyncio
async def test_list_providers_and_options_use_configured_registry_provider(scope_api_client: SimpleNamespace) -> None:
    providers_response = await scope_api_client.client.get("/api/v1/admin/scopes/providers")

    assert providers_response.status_code == 200
    assert providers_response.json() == {
        "providers": [
            {
                "id": "teams",
                "provider_id": "teams",
                "label": "Teams",
                "display_name": "Teams",
                "description": "Team and user scopes",
                "levels": [
                    {
                        "id": "team",
                        "label": "Team",
                        "description": None,
                        "parent_level_id": None,
                        "required": True,
                        "placeholder": None,
                        "search_placeholder": "Search teams",
                        "can_enter": None,
                        "can_grant": None,
                        "can_create": None,
                        "empty_label": None,
                        "metadata": {},
                    },
                    {
                        "id": "user",
                        "label": "User",
                        "description": None,
                        "parent_level_id": "team",
                        "required": True,
                        "placeholder": None,
                        "search_placeholder": None,
                        "can_enter": None,
                        "can_grant": None,
                        "can_create": None,
                        "empty_label": None,
                        "metadata": {},
                    },
                ],
                "metadata": {},
            }
        ]
    }

    options_response = await scope_api_client.client.get(
        "/api/v1/admin/scopes/options",
        params={
            "provider_id": "teams",
            "level_id": "user",
            "parent_level_id": "team",
            "parent_value": "engineering",
        },
    )

    assert options_response.status_code == 200
    assert options_response.json()["items"] == [
        {
            "id": "user:avery",
            "label": "Avery",
            "value": "avery",
            "level_id": "user",
            "display_name": "Avery",
            "description": None,
            "parent_level_id": "team",
            "parent_value": "engineering",
            "disabled": False,
            "metadata": {"role": "lead"},
            "ref": {"provider": "teams", "scope_type": "user", "scope_id": "avery"},
            "parent_ref": {"provider": "teams", "scope_type": "team", "scope_id": "engineering"},
        }
    ]
    principal, parent = scope_api_client.directory_provider.calls[-1]
    assert principal.subject == "auth0|admin"
    assert parent == ScopeRef(provider="teams", scope_type="team", scope_id="engineering")


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/api/v1/admin/scopes/options", "/api/v1/scopes/options"])
async def test_cold_directory_is_retryable_and_recovers_without_changing_selection(
    scope_api_client: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    parent = ScopeRef(provider="teams", scope_type="team", scope_id="engineering")
    option = ScopeOption(
        ref=ScopeRef(provider="teams", scope_type="user", scope_id="avery"),
        display_name="Avery",
        parent_ref=parent,
    )
    monkeypatch.setattr(
        scope_api_client.directory_provider,
        "list_scope_options",
        AsyncMock(side_effect=[ScopeDirectoryLoadingError(retry_after_seconds=1.2), [option]]),
    )
    params = {
        "provider_id": "teams",
        "level_id": "user",
        "parent_level_id": "team",
        "parent_value": "engineering",
    }
    response = await scope_api_client.client.get(route, params=params, headers={"Origin": "http://localhost:3000"})
    assert response.status_code == 503
    assert response.headers["retry-after"] == "2"
    assert response.headers["access-control-allow-origin"] == "http://localhost:3000"
    expected = {
        "error": "scope_directory_loading",
        "error_source": "agentflow",
        "error_category": "scope_directory",
        "retryable": True,
        "message": "Scope directory options are still loading. Retry shortly.",
        "details": None,
    }
    expected.update(
        code="scope_directory_loading",
        request_id=response.headers["x-request-id"],
        retry_after_seconds=2,
        detail=expected["message"],
    )
    assert response.json() == expected

    recovered = await scope_api_client.client.get(route, params=params)
    assert recovered.status_code == 200
    assert recovered.json()["items"] == recovered.json()["options"]
    assert len(recovered.json()["items"]) == 1
    item = recovered.json()["items"][0]
    assert item["ref"] == {"provider": "teams", "scope_type": "user", "scope_id": "avery"}
    assert item["parent_ref"] == {"provider": "teams", "scope_type": "team", "scope_id": "engineering"}


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/api/v1/admin/scopes/options", "/api/v1/scopes/options"])
async def test_real_directory_failure_is_not_mislabeled_as_loading(
    scope_api_client: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    monkeypatch.setattr(
        scope_api_client.directory_provider,
        "list_scope_options",
        AsyncMock(side_effect=ScopeDirectoryError("Directory request failed")),
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        response = await client.get(
            route,
            params={"provider_id": "teams", "parent_level_id": "team", "parent_value": "engineering"},
        )
    assert response.status_code == 500
    assert "retry-after" not in response.headers
    assert "scope_directory_loading" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_level,parent_value", [("team", ""), ("", "engineering"), ("team", "  ")])
async def test_empty_parent_scope_returns_client_error_without_directory_lookup(
    scope_api_client: SimpleNamespace, parent_level: str, parent_value: str
) -> None:
    response = await scope_api_client.client.get(
        "/api/v1/admin/scopes/options",
        params={"provider_id": "teams", "parent_level_id": parent_level, "parent_value": parent_value},
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "Parent scope fields must be non-empty when provided"
    assert scope_api_client.directory_provider.calls == []


@pytest.mark.asyncio
async def test_path_and_effective_config_use_resolver_and_scoped_storage(scope_api_client: SimpleNamespace) -> None:
    path_response = await scope_api_client.client.get(
        "/api/v1/admin/scopes/path",
        params={"provider_id": "teams", "scope_type": "user", "scope_id": "avery"},
    )

    assert path_response.status_code == 200
    assert path_response.json()["resolved"] is True
    assert path_response.json()["path"] == [
        {"provider": "teams", "scope_type": "team", "scope_id": "engineering"},
        {"provider": "teams", "scope_type": "user", "scope_id": "avery"},
    ]

    effective_response = await scope_api_client.client.get(
        "/api/v1/admin/scopes/effective-config",
        params={"provider_id": "teams", "scope_type": "user", "scope_id": "avery"},
    )

    assert effective_response.status_code == 200
    body = effective_response.json()
    assert body["config"] == {"theme": {"density": "compact", "accent": "green"}, "enabled": True}
    assert [source["override_id"] for source in body["sources"][1:]] == ["override-team", "override-user"]
    assert body["resource_bindings"] == [
        {
            "id": "binding-user",
            "provider": "teams",
            "scope_type": "user",
            "scope_id": "avery",
            "resource_type": "knowledge_base",
            "resource_id": "kb-user",
            "binding_action": "add",
            "binding_document": {},
            "inheritance_policy": "inherit",
            "included_external_scope_ids": [],
            "excluded_external_scope_ids": [],
            "created_at": None,
            "updated_at": None,
        }
    ]
    assert body["resource_decisions"] == [
        {
            "version": "v1",
            "resource_type": "knowledge_base",
            "resource_id": "kb-user",
            "strategy": "catalog",
            "binding_action": "add",
            "enabled": True,
            "binding_document": {},
            "source_type": "local",
            "provider": "teams",
            "scope_type": "user",
            "scope_id": "avery",
            "binding_id": "binding-user",
            "registered": True,
        }
    ]


@pytest.mark.asyncio
async def test_effective_config_rejects_explicit_path_that_differs_from_resolver(
    scope_api_client: SimpleNamespace,
) -> None:
    response = await scope_api_client.client.post(
        "/api/v1/admin/scopes/effective-config",
        json={
            "provider_id": "teams",
            "scope": {"scope_type": "account", "scope_id": "account-1"},
            "path": [
                {"scope_type": "product", "scope_id": "product-a"},
                {"scope_type": "hq", "scope_id": "wrong-hq"},
                {"scope_type": "account", "scope_id": "account-1"},
            ],
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Effective-config path must exactly match the resolved scope path."


@pytest.mark.asyncio
async def test_effective_config_supports_tenant_default_hq_and_account_overrides(
    scope_api_client: SimpleNamespace,
) -> None:
    tenant_default_response = await scope_api_client.client.post(
        "/api/v1/admin/scopes/effective-config",
        json={
            "provider_id": "teams",
            "tenant_baseline": {"routing": {"queue": "tenant"}, "features": {"chat": True}},
        },
    )

    assert tenant_default_response.status_code == 200
    tenant_body = tenant_default_response.json()
    assert tenant_body["path"] == []
    assert tenant_body["config"] == {"routing": {"queue": "tenant"}, "features": {"chat": True}}
    assert tenant_body["sources"] == [
        {
            "source_type": "tenant_baseline",
            "provider": "teams",
            "scope_type": None,
            "scope_id": None,
            "display_name": "Tenant baseline",
            "document": {"routing": {"queue": "tenant"}, "features": {"chat": True}},
            "override_id": None,
        }
    ]

    hq_response = await scope_api_client.client.post(
        "/api/v1/admin/scopes/effective-config",
        json={
            "provider_id": "teams",
            "tenant_baseline": {"routing": {"queue": "tenant"}, "features": {"chat": True}},
            "path": [
                {"scope_type": "product", "scope_id": "product-a"},
                {"scope_type": "hq", "scope_id": "hq-1"},
            ],
        },
    )

    assert hq_response.status_code == 200
    hq_body = hq_response.json()
    assert hq_body["config"] == {
        "routing": {"queue": "hq"},
        "features": {"chat": True, "hq_tools": True},
    }
    assert [source["override_id"] for source in hq_body["sources"][1:]] == ["override-hq"]

    account_response = await scope_api_client.client.post(
        "/api/v1/admin/scopes/effective-config",
        json={
            "provider_id": "teams",
            "tenant_baseline": {"routing": {"queue": "tenant"}, "features": {"chat": True}},
            "path": [
                {"scope_type": "product", "scope_id": "product-a"},
                {"scope_type": "hq", "scope_id": "hq-1"},
                {"scope_type": "account", "scope_id": "account-1"},
            ],
        },
    )

    assert account_response.status_code == 200
    account_body = account_response.json()
    assert account_body["config"] == {
        "routing": {"queue": "account"},
        "features": {"chat": True, "hq_tools": True, "account_tools": True},
    }
    assert [source["override_id"] for source in account_body["sources"][1:]] == [
        "override-hq",
        "override-account",
    ]


@pytest.mark.asyncio
async def test_local_override_get_returns_override_or_null(scope_api_client: SimpleNamespace) -> None:
    override_response = await scope_api_client.client.get(
        "/api/v1/admin/scopes/overrides",
        params={"provider_id": "teams", "scope_type": "team", "scope_id": "engineering"},
    )

    assert override_response.status_code == 200
    assert override_response.json()["override"]["id"] == "override-team"
    assert override_response.json()["override"]["override_document"] == {
        "theme": {"density": "compact"},
        "enabled": True,
    }

    fallback_response = await scope_api_client.client.get(
        "/api/v1/admin/scopes/overrides",
        params={"provider_id": "teams", "scope_type": "account", "scope_id": "missing-account"},
    )

    assert fallback_response.status_code == 200
    assert fallback_response.json() == {
        "provider_id": "teams",
        "scope_type": "account",
        "scope_id": "missing-account",
        "override": None,
    }


@pytest.mark.asyncio
async def test_override_upsert_and_clear_use_scoped_config_service(scope_api_client: SimpleNamespace) -> None:
    upsert_response = await scope_api_client.client.put(
        "/api/v1/admin/scopes/overrides",
        json={
            "provider_id": "teams",
            "scope_type": "team",
            "scope_id": "engineering",
            "display_name": "Engineering",
            "override_document": {"theme": {"density": "compact"}},
        },
    )

    assert upsert_response.status_code == 200
    assert upsert_response.json()["updated_by_user_id"] == canonical_test_user_id("auth0|admin")
    assert scope_api_client.override_service.upserts == [
        {
            "provider": "teams",
            "scope_type": "team",
            "scope_id": "engineering",
            "display_name": "Engineering",
            "override_document": {"theme": {"density": "compact"}},
            "expected_lock_version": 0,
            "user_id": canonical_test_user_id("auth0|admin"),
        }
    ]

    stale_response = await scope_api_client.client.put(
        "/api/v1/admin/scopes/overrides",
        json={
            "provider_id": "teams",
            "scope_type": "team",
            "scope_id": "engineering",
            "override_document": {},
            "expected_lock_version": 99,
        },
    )
    assert stale_response.status_code == 409
    assert stale_response.json()["detail"] == "Scoped configuration changed; reload before saving"
    assert stale_response.json()["code"] == "scope_config_conflict"
    assert len(scope_api_client.override_service.upserts) == 1

    delete_response = await scope_api_client.client.delete(
        "/api/v1/admin/scopes/overrides",
        params={"provider_id": "teams", "scope_type": "team", "scope_id": "engineering"},
    )

    assert delete_response.status_code == 200
    assert delete_response.json() == {"deleted": True}
    assert scope_api_client.override_service.clears == [("teams", "team", "engineering")]
    assert scope_api_client.override_service.last_clear_audit[0] == canonical_test_user_id("auth0|admin")
    assert scope_api_client.override_service.last_clear_audit[2] == "Administrative scoped configuration removal"


@pytest.mark.parametrize(
    "change", [{"provider_id": "TEAMS"}, {"scope_id": " account-1"}, {"display_name": ""}, {"override_document": None}]
)
async def test_scoped_override_rejects_ambiguous_inputs_before_mutation(scope_api_client, change):
    payload = {"provider_id": "teams", "scope_type": "account", "scope_id": "account-1", "override_document": {}}
    response = await scope_api_client.client.put("/api/v1/admin/scopes/overrides", json={**payload, **change})
    assert response.status_code == 422
    assert not scope_api_client.override_service.upserts


@pytest.mark.asyncio
async def test_budget_patch_uses_section_cas_and_reports_stale_writes(
    scope_api_client: SimpleNamespace,
) -> None:
    response = await scope_api_client.client.patch(
        "/api/v1/admin/scopes/overrides/budget",
        json={
            "provider_id": "teams",
            "scope_type": "account",
            "scope_id": "account-1",
            "expected_lock_version": 2,
            "display_name": "Account One",
            "fields": {"monthly_budget_usd": 250, "pool_enabled": False},
            "reason": "Account approved independent funding",
        },
    )

    assert response.status_code == 200
    assert response.json()["lock_version"] == 3
    assert scope_api_client.override_service.last_patch_audit[0] == canonical_test_user_id("auth0|admin")
    assert scope_api_client.override_service.last_patch_audit[2] == "Account approved independent funding"
    assert scope_api_client.override_service.patches == [
        {
            "provider": "teams",
            "scope_type": "account",
            "scope_id": "account-1",
            "section": "budget",
            "fields": {"monthly_budget_usd": 250, "pool_enabled": False},
            "expected_lock_version": 2,
            "display_name": "Account One",
            "user_id": canonical_test_user_id("auth0|admin"),
        }
    ]

    stale = await scope_api_client.client.patch(
        "/api/v1/admin/scopes/overrides/budget",
        json={
            "provider_id": "teams",
            "scope_type": "account",
            "scope_id": "account-1",
            "expected_lock_version": 99,
            "fields": {"monthly_budget_usd": 300},
        },
    )
    assert stale.status_code == 409
    assert stale.json()["detail"] == "Scoped configuration changed; reload before saving"


@pytest.mark.asyncio
async def test_budget_patch_rejects_noncanonical_account_ancestry(
    scope_api_client: SimpleNamespace,
) -> None:
    _replace_provider("scope_resolver", "teams", _RejectingValidatedScopeResolver())

    response = await scope_api_client.client.patch(
        "/api/v1/admin/scopes/overrides/budget",
        json={
            "provider_id": "teams",
            "scope_type": "account",
            "scope_id": "sibling-account",
            "expected_lock_version": 2,
            "fields": {"monthly_budget_usd": 250},
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Scope path is invalid."
    assert response.json()["code"] == "scope_path_invalid"
    assert scope_api_client.override_service.patches == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "request_kwargs"),
    [
        (
            "GET",
            "/api/v1/admin/scopes/resource-bindings",
            {
                "params": {
                    "provider_id": "teams",
                    "scope_type": "account",
                    "scope_id": "sibling-account",
                    "resource_type": "knowledge_base",
                }
            },
        ),
        (
            "PUT",
            "/api/v1/admin/scopes/overrides",
            {
                "json": {
                    "provider_id": "teams",
                    "scope_type": "account",
                    "scope_id": "sibling-account",
                    "override_document": {"budget": {"monthly_budget_usd": 250}},
                }
            },
        ),
        (
            "DELETE",
            "/api/v1/admin/scopes/overrides",
            {
                "params": {
                    "provider_id": "teams",
                    "scope_type": "account",
                    "scope_id": "sibling-account",
                }
            },
        ),
        (
            "PUT",
            "/api/v1/admin/scopes/resource-bindings",
            {
                "json": {
                    "provider_id": "teams",
                    "scope_type": "account",
                    "scope_id": "sibling-account",
                    "resource_type": "knowledge_base",
                    "resource_id": "33333333-3333-3333-3333-333333333333",
                }
            },
        ),
        (
            "DELETE",
            "/api/v1/admin/scopes/resource-bindings",
            {
                "params": {
                    "provider_id": "teams",
                    "scope_type": "account",
                    "scope_id": "sibling-account",
                    "resource_type": "knowledge_base",
                    "resource_id": "33333333-3333-3333-3333-333333333333",
                }
            },
        ),
    ],
)
async def test_scoped_mutations_reject_noncanonical_ancestry(
    scope_api_client: SimpleNamespace,
    method: str,
    path: str,
    request_kwargs: dict[str, Any],
) -> None:
    _replace_provider("scope_resolver", "teams", _RejectingValidatedScopeResolver())

    response = await scope_api_client.client.request(method, path, **request_kwargs)

    assert response.status_code == 400
    assert response.json()["detail"] == "Scope path is invalid."
    assert response.json()["code"] == "scope_path_invalid"
    assert scope_api_client.override_service.upserts == []
    assert scope_api_client.override_service.clears == []
    assert scope_api_client.binding_service.upserts == []
    assert scope_api_client.binding_service.deletes == []


@pytest.mark.asyncio
async def test_resource_binding_list_upsert_and_delete_use_scoped_service(
    scope_api_client: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        admin_scopes,
        "load_knowledge_base_without_initialization",
        AsyncMock(
            return_value=SimpleNamespace(
                id="11111111-1111-1111-1111-111111111111",
                owner_scope=ScopeRef(provider="teams", scope_type="hq", scope_id="hq-1"),
            )
        ),
    )
    list_response = await scope_api_client.client.get(
        "/api/v1/admin/scopes/resource-bindings",
        params={"provider_id": "teams", "scope_type": "user", "scope_id": "avery"},
    )

    assert list_response.status_code == 200
    assert list_response.json()["items"] == [
        {
            "id": "binding-user",
            "provider": "teams",
            "scope_type": "user",
            "scope_id": "avery",
            "resource_type": "knowledge_base",
            "resource_id": "kb-user",
            "binding_action": "add",
            "binding_document": {},
            "inheritance_policy": "inherit",
            "included_external_scope_ids": [],
            "excluded_external_scope_ids": [],
            "created_at": None,
            "updated_at": None,
        }
    ]

    filtered_response = await scope_api_client.client.get(
        "/api/v1/admin/scopes/resource-bindings",
        params={
            "provider_id": "teams",
            "scope_type": "account",
            "scope_id": "account-1",
            "resource_type": "knowledge-base",
            "resource_id": "11111111-1111-1111-1111-111111111111",
        },
    )
    assert filtered_response.status_code == 200
    assert scope_api_client.binding_service.lists[-1] == {
        "provider": "teams",
        "scope_type": "account",
        "scope_id": "account-1",
        "resource_type": "knowledge_base",
        "resource_id": "11111111-1111-1111-1111-111111111111",
    }

    upsert_response = await scope_api_client.client.put(
        "/api/v1/admin/scopes/resource-bindings",
        json={
            "provider_id": "teams",
            "scope_type": "account",
            "scope_id": "account-1",
            "resource_type": "knowledge-base",
            "resource_id": "11111111-1111-1111-1111-111111111111",
            "binding": "override",
            "binding_document": {"mode": "selected"},
            "included_external_scope_ids": ["account-1"],
            "excluded_external_scope_ids": ["account-2"],
        },
    )

    assert upsert_response.status_code == 200
    assert upsert_response.json()["id"] == "binding-saved"
    assert scope_api_client.binding_service.upserts == [
        {
            "provider": "teams",
            "scope_type": "account",
            "scope_id": "account-1",
            "resource_type": "knowledge_base",
            "resource_id": "11111111-1111-1111-1111-111111111111",
            "binding_action": "override",
            "binding_document": {"mode": "selected"},
            "inheritance_policy": "inherit",
            "included_external_scope_ids": ["account-1"],
            "excluded_external_scope_ids": ["account-2"],
        }
    ]

    delete_response = await scope_api_client.client.delete(
        "/api/v1/admin/scopes/resource-bindings",
        params={
            "provider_id": "teams",
            "scope_type": "account",
            "scope_id": "account-1",
            "resource_type": "knowledge_base",
            "resource_id": "11111111-1111-1111-1111-111111111111",
        },
    )

    assert delete_response.status_code == 200
    assert delete_response.json() == {"deleted": True}
    assert scope_api_client.binding_service.deletes == [
        ("teams", "account", "account-1", "knowledge_base", "11111111-1111-1111-1111-111111111111")
    ]


@pytest.mark.asyncio
async def test_resource_binding_list_and_delete_can_clean_up_an_unresolvable_kb_identity(
    scope_api_client: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        admin_scopes,
        "load_knowledge_base_without_initialization",
        AsyncMock(return_value=None),
    )
    params = {
        "provider_id": "teams",
        "scope_type": "account",
        "scope_id": "account-1",
        "resource_type": "knowledge-base",
        "resource_id": "22222222-2222-2222-2222-222222222222",
    }

    list_response = await scope_api_client.client.get(
        "/api/v1/admin/scopes/resource-bindings",
        params=params,
    )
    delete_response = await scope_api_client.client.delete(
        "/api/v1/admin/scopes/resource-bindings",
        params=params,
    )

    assert list_response.status_code == 200
    assert scope_api_client.binding_service.lists[-1]["resource_type"] == "knowledge_base"
    assert scope_api_client.binding_service.lists[-1]["resource_id"] == "22222222-2222-2222-2222-222222222222"
    assert delete_response.status_code == 200
    assert scope_api_client.binding_service.deletes[-1] == (
        "teams",
        "account",
        "account-1",
        "knowledge_base",
        "22222222-2222-2222-2222-222222222222",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("resource_type", ["knowledge_base", "knowledge-base"])
async def test_resource_binding_cannot_grant_sibling_knowledge_base(
    scope_api_client: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    resource_type: str,
) -> None:
    monkeypatch.setattr(
        admin_scopes,
        "load_knowledge_base_without_initialization",
        AsyncMock(
            return_value=SimpleNamespace(
                id="33333333-3333-3333-3333-333333333333",
                owner_scope=ScopeRef(provider="teams", scope_type="hq", scope_id="hq-2"),
            )
        ),
    )

    response = await scope_api_client.client.put(
        "/api/v1/admin/scopes/resource-bindings",
        json={
            "provider_id": "teams",
            "scope_type": "account",
            "scope_id": "account-1",
            "resource_type": resource_type,
            "resource_id": "33333333-3333-3333-3333-333333333333",
        },
    )

    assert response.status_code == 404
    assert scope_api_client.binding_service.upserts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        (
            "PUT",
            "/api/v1/admin/scopes/overrides",
            {
                "provider_id": "teams",
                "scope_type": "account",
                "scope_id": "unresolved",
                "override_document": {"memoryPolicy": {"archival_limit": 2}},
            },
        ),
        (
            "PUT",
            "/api/v1/admin/scopes/resource-bindings",
            {
                "provider_id": "teams",
                "scope_type": "account",
                "scope_id": "unresolved",
                "resource_type": "knowledge_base",
                "resource_id": "11111111-1111-1111-1111-111111111111",
                "binding_action": "add",
            },
        ),
    ],
)
async def test_scoped_mutations_reject_unresolved_leaf(
    scope_api_client: SimpleNamespace,
    method: str,
    path: str,
    payload: dict[str, Any],
) -> None:
    response = await scope_api_client.client.request(method, path, json=payload)

    assert response.status_code == 400
    assert response.json()["detail"] == "Scoped mutation target must resolve to an exact canonical path."
    assert scope_api_client.override_service.upserts == []
    assert scope_api_client.binding_service.upserts == []


@pytest.mark.asyncio
async def test_tenant_mapping_crud_and_provider_resolution(scope_api_client: SimpleNamespace) -> None:
    list_response = await scope_api_client.client.get(
        "/api/v1/admin/scopes/tenant-mappings",
        params={"provider_id": "teams"},
    )

    assert list_response.status_code == 200
    assert list_response.json()["items"][0]["external_scope_id"] == "engineering"

    upsert_response = await scope_api_client.client.put(
        "/api/v1/admin/scopes/tenant-mappings",
        json={
            "provider_id": "teams",
            "external_scope_type": "team",
            "external_scope_id": "engineering",
            "agentflow_tenant": "tenant_a",
            "display_name": "Engineering",
        },
    )

    assert upsert_response.status_code == 200
    assert upsert_response.json()["id"] == "mapping-saved"
    assert scope_api_client.tenant_mapping_service.upserts[-1] == {
        "provider": "teams",
        "external_scope_type": "team",
        "external_scope_id": "engineering",
        "agentflow_tenant": "tenant_a",
        "display_name": "Engineering",
    }

    resolve_response = await scope_api_client.client.post(
        "/api/v1/admin/scopes/tenant-mappings/resolve",
        json={"provider_id": "teams", "scope_type": "team", "scope_id": "engineering", "persist": True},
    )

    assert resolve_response.status_code == 200
    assert resolve_response.json()["source"] == "provider"
    assert resolve_response.json()["persisted"] is True
    assert scope_api_client.tenant_mapping_service.upserts[-1]["external_scope_id"] == "engineering"

    delete_response = await scope_api_client.client.delete(
        "/api/v1/admin/scopes/tenant-mappings",
        params={"provider_id": "teams", "external_scope_type": "team", "external_scope_id": "engineering"},
    )

    assert delete_response.status_code == 200
    assert delete_response.json() == {"deleted": True}
    assert scope_api_client.tenant_mapping_service.deletes == [("teams", "team", "engineering")]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["put", "delete"])
@pytest.mark.parametrize("inactive", [True, False])
async def test_binding_ownership_barrier_returns_exact_error(scope_api_client, monkeypatch, method, inactive):
    from agentflow_core.catalog_authoring.catalog_ownership_activation import (
        CatalogOwnershipActivationUnavailable,
        CatalogOwnershipInactive,
    )

    error = CatalogOwnershipInactive() if inactive else CatalogOwnershipActivationUnavailable()
    monkeypatch.setattr(
        admin_scopes,
        "load_knowledge_base_without_initialization",
        AsyncMock(
            return_value=SimpleNamespace(
                id="11111111-1111-1111-1111-111111111111",
                owner_scope=ScopeRef(provider="teams", scope_type="hq", scope_id="hq-1"),
            )
        ),
    )
    name = "upsert_binding" if method == "put" else "delete_binding"
    monkeypatch.setattr(scope_api_client.binding_service, name, AsyncMock(side_effect=error))
    payload = {
        "provider_id": "teams",
        "scope_type": "account",
        "scope_id": "account-1",
        "resource_type": "knowledge_base",
        "resource_id": "11111111-1111-1111-1111-111111111111",
    }
    if method == "put":
        response = await scope_api_client.client.put("/api/v1/admin/scopes/resource-bindings", json=payload)
    else:
        response = await scope_api_client.client.delete("/api/v1/admin/scopes/resource-bindings", params=payload)
    assert response.status_code == (409 if inactive else 503)
    assert response.json()["detail"] == {"code": error.code, "message": str(error)}
    assert response.json()["code"] == error.code
    assert response.headers["X-AgentFlow-Error-Code"] == error.code


_MANAGE = "/api/v1/admin/scopes/management"
_ROOT = {"provider": "teams", "scope_type": "team", "scope_id": "engineering"}
_LEAF = {"provider": "teams", "scope_type": "user", "scope_id": "avery"}
_TARGET = {"path": [_ROOT, _LEAF], "subject": "id|member"}


@pytest.fixture
def management(scope_api_client, monkeypatch):
    directory = scope_api_client.directory_provider
    directory.scope_levels = (
        ScopeLevel("team", "Group", can_create=True, can_grant=False),
        ScopeLevel("user", "Unit", parent="team", can_create=True, can_grant=True),
    )
    audit = AsyncMock()
    monkeypatch.setattr(scope_management, "record_audit_event", audit)
    monkeypatch.setattr(scope_management, "get_current_tenant", lambda: "tenant_a")
    return SimpleNamespace(directory=directory, client=scope_api_client.client, audit=audit)


@pytest.mark.asyncio
async def test_management_requires_explicit_callbacks_and_level_permission(management, app_dependency_overrides):
    provider = management.directory
    provider.grant_access = AsyncMock()
    url = _MANAGE + "?provider_id=teams"
    assert (await management.client.get(url)).json() == {"provider_id": "teams", "operations": [], "by_level": {}}
    response = await management.client.post(_MANAGE + "/grants/grant", json=_TARGET)
    assert (response.status_code, response.json()["code"]) == (403, "scope_operation_unsupported")
    provider.scope_management = ScopeManagement(grant=provider.grant_access)
    assert (await management.client.get(url)).json() == {
        "provider_id": "teams",
        "operations": ["grant"],
        "by_level": {"team": [], "user": ["grant"]},
    }
    for path, status, code in [
        ([_ROOT], 403, "scope_operation_unsupported"),
        ([_LEAF], 400, "scope_path_invalid"),
        ([dict(_ROOT, provider="foreign"), _LEAF], 400, "scope_path_invalid"),
        ([dict(_ROOT, scope_id="wrong"), _LEAF], 400, "scope_path_invalid"),
    ]:
        response = await management.client.post(_MANAGE + "/grants/grant", json=dict(_TARGET, path=path))
        assert (response.status_code, response.json()["code"]) == (status, code)
    app_dependency_overrides[get_current_principal] = lambda: _admin_user().model_copy(update={"token_scopes": ()})
    response = await management.client.post(_MANAGE + "/grants/grant", json=_TARGET)
    assert (response.status_code, response.json()["code"]) == (403, "permission_denied")
    provider.grant_access.assert_not_awaited()
    management.audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_management_create_compare_and_swap_and_audit(management):
    class RootResolver(_FakeScopeResolver):
        async def resolve_scope_path(self, *, principal, scope):
            return ScopePath(segments=(ScopeOption(ref=ScopeRef(**_ROOT), display_name="Engineering"),))

    _replace_provider("scope_resolver", "teams", RootResolver())
    revision = 0

    async def create(actor, request):
        nonlocal revision
        if revision:
            raise ScopeManagementConflict
        revision = 1
        return ManagedScope(
            tenant_name=actor.tenant_name, path=(ScopeRef(**_ROOT),), name=request.name, revision=revision
        )

    async def rename(actor, request):
        nonlocal revision
        if request.revision != revision:
            raise ScopeManagementConflict
        revision += 1
        return ManagedScope(tenant_name=actor.tenant_name, path=request.path, name=request.name, revision=revision)

    management.directory.scope_management = ScopeManagement(create=create, rename=rename)
    payload = {"provider_id": "teams", "level": "team", "parent_path": [], "name": "Engineering"}
    for route, body, version in [
        ("create", payload, 1),
        ("rename", {"path": [_ROOT], "name": "A", "revision": 1}, 2),
    ]:
        url = f"{_MANAGE}/{route}"
        response = await management.client.post(url, json=body)
        assert response.status_code == 200, response.text
        assert response.json()["revision"] == version
        intent, outcome = [call.kwargs for call in management.audit.await_args_list[-2:]]
        assert (intent["action"], intent["after"]["target"]) == (f"scope.{route}.intent", body)
        assert outcome["actor_user_id"] == _admin_user().user_id
        assert outcome["action"] == f"scope.{route}.outcome"
        assert outcome["after"] == {
            "operation_id": intent["after"]["operation_id"],
            "status": "completed",
            "changed": True,
            "result": response.json(),
        }
        response = await management.client.post(url, json=body)
        assert (response.status_code, response.json()["code"]) == (409, "scope_management_conflict")
        intent, outcome = [call.kwargs for call in management.audit.await_args_list[-2:]]
        assert outcome["after"] == {
            "operation_id": intent["after"]["operation_id"],
            "status": "conflict",
            "changed": False,
            "error_type": "ScopeManagementConflict",
        }
    assert management.audit.await_count == 8


@pytest.mark.asyncio
async def test_direct_grants_are_idempotent_and_runtime_rechecks_the_same_subject(management):
    direct = False

    async def change(actor, request, *, enabled):
        nonlocal direct
        changed = enabled != direct
        direct = enabled
        return ScopeGrantChange(
            tenant_name=actor.tenant_name, path=request.path, subject=request.subject, direct=direct, changed=changed
        )

    async def lookup(actor, request):
        return ScopeGrantList(
            tenant_name=actor.tenant_name,
            path=request.path,
            subject=request.subject,
            direct=direct,
            inherited_from=request.path[:-1] if direct else (),
            truncated=False,
        )

    class Resolver(_FakeScopeResolver):
        async def resolve_validated_scope_path(self, *, principal, path):
            if principal.subject == _TARGET["subject"] and not direct:
                raise ValueError("revoked")
            return await super().resolve_validated_scope_path(principal=principal, path=path)

    _replace_provider("scope_resolver", "teams", Resolver())
    management.directory.scope_management = ScopeManagement(
        grant=partial(change, enabled=True), revoke=partial(change, enabled=False), list_grants=lookup
    )
    snapshot = {
        "runtime_provider": "teams",
        "runtime_principal": {
            "provider": "login",
            "issuer": "issuer",
            "subject": _TARGET["subject"],
            "tenantName": "tenant_a",
            "principalType": "user",
            "scopes": [],
        },
        "scope_path": [
            {"provider": "teams", "scopeType": r["scope_type"], "scopeId": r["scope_id"]} for r in (_ROOT, _LEAF)
        ],
    }
    for op in ("grant", "revoke"):
        for changed in (True, False):
            response = await management.client.post(f"{_MANAGE}/grants/{op}", json=_TARGET)
            assert response.status_code == 200, response.text
            assert response.json() == dict(_TARGET, tenant_name="tenant_a", changed=changed, direct=op == "grant")
        response = await management.client.post(_MANAGE + "/grants/list", json=dict(_TARGET, limit=1))
        assert response.json() == dict(
            _TARGET,
            tenant_name="tenant_a",
            direct=op == "grant",
            inherited_from=[_ROOT] if op == "grant" else [],
            truncated=False,
        )
        if op == "grant":
            await _validate_runtime_snapshot_scope(**snapshot)
        else:
            with pytest.raises(ApiError) as stale:
                await _validate_runtime_snapshot_scope(**snapshot)
            assert (stale.value.status_code, stale.value.code) == (401, "runtime_scope_invalid")
    assert management.audit.await_count == 8
    for index, op in enumerate(("grant", "grant", "revoke", "revoke")):
        intent, outcome = [call.kwargs for call in management.audit.await_args_list[2 * index : 2 * index + 2]]
        assert intent["action"] == f"scope.{op}.intent"
        assert intent["after"]["target"] == _TARGET
        assert outcome["action"] == f"scope.{op}.outcome"
        assert outcome["after"]["status"] == "completed"
        assert outcome["after"]["changed"] is (index % 2 == 0)
        assert outcome["after"]["operation_id"] == intent["after"]["operation_id"]


@pytest.mark.asyncio
async def test_mismatched_and_lost_write_answers_never_look_like_refusals(management):
    grant = AsyncMock()
    management.directory.scope_management = ScopeManagement(grant=grant)
    result = ScopeGrantChange.model_validate(dict(_TARGET, tenant_name="tenant_a", direct=True, changed=True))
    grant.side_effect = [
        result.model_copy(update={"subject": "other"}),
        result.model_copy(update={"tenant_name": "other"}),
        result.model_copy(update={"path": (ScopeRef(**_LEAF),)}),
        RuntimeError("secret"),
        ScopeManagementDenied("secret"),
    ]
    for error_type in ("ValueError", "ValueError", "ValueError", "RuntimeError"):
        response = await management.client.post(_MANAGE + "/grants/grant", json=_TARGET)
        intent, outcome = [call.kwargs for call in management.audit.await_args_list[-2:]]
        operation_id = intent["after"]["operation_id"]
        assert (response.status_code, response.json()["code"], response.json()["details"]) == (
            502,
            "scope_write_unconfirmed",
            {"stage": "provider", "operation_id": operation_id},
        )
        assert outcome["after"] == {"operation_id": operation_id, "status": "unconfirmed", "error_type": error_type}
        assert "secret" not in response.text
    response = await management.client.post(_MANAGE + "/grants/grant", json=_TARGET)
    assert (response.status_code, response.json()["code"]) == (403, "scope_management_denied")
    intent, outcome = [call.kwargs for call in management.audit.await_args_list[-2:]]
    assert outcome["after"] == {
        "operation_id": intent["after"]["operation_id"],
        "status": "refused",
        "changed": False,
        "error_type": "ScopeManagementDenied",
    }
    assert grant.await_count == 5
    assert management.audit.await_count == 10


@pytest.mark.asyncio
async def test_management_rejects_mismapped_roots_before_dispatch(management):
    grant = AsyncMock()
    management.directory.scope_management = ScopeManagement(grant=grant)
    mapper = AsyncMock()
    _replace_provider("tenant_mapping", "teams", mapper)
    for tenant, scope in [("other", _ROOT), ("tenant_a", _LEAF)]:
        mapper.resolve_tenant_mapping.return_value = PluginTenantMapping(
            provider="teams", scope=ScopeRef(**scope), tenant_name=tenant
        )
        response = await management.client.post(_MANAGE + "/grants/grant", json=_TARGET)
        assert (response.status_code, response.json()["code"]) == (403, "scope_tenant_mismatch")
    grant.assert_not_awaited()
    management.audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_management_bounds_and_validates_inherited_sources(management):
    lookup = AsyncMock()
    management.directory.scope_management = ScopeManagement(list_grants=lookup)
    url = _MANAGE + "/grants/list"
    for limit in (0, 101, "1"):
        assert (await management.client.post(url, json=dict(_TARGET, limit=limit))).status_code == 422
    lookup.assert_not_awaited()
    lookup.return_value = ScopeGrantList.model_validate(
        dict(_TARGET, tenant_name="tenant_a", direct=False, inherited_from=[_LEAF], truncated=False)
    )
    response = await management.client.post(url, json=_TARGET)
    assert (response.status_code, response.json()["code"]) == (502, "scope_provider_unavailable")
    lookup.assert_awaited_once()
    management.audit.assert_not_awaited()


def _accepting_resolver(*, disabled=False):
    async def resolve(*, principal, path):
        return ScopePath(
            segments=tuple(
                ScopeOption(
                    ref=ref,
                    display_name=ref.scope_id,
                    parent_ref=path[index - 1] if index else None,
                    disabled=disabled and index == 0,
                )
                for index, ref in enumerate(path)
            )
        )

    resolver = SimpleNamespace(resolve_validated_scope_path=AsyncMock(side_effect=resolve))
    _replace_provider("scope_resolver", "teams", resolver)
    return resolver.resolve_validated_scope_path


@pytest.mark.asyncio
async def test_management_runtime_requires_complete_session_prefix(management, app_dependency_overrides):
    resolve = _accepting_resolver()

    async def lookup(actor, request):
        return ScopeGrantList(
            tenant_name=actor.tenant_name,
            path=request.path,
            subject=request.subject,
            direct=False,
            inherited_from=(),
            truncated=False,
        )

    read = AsyncMock(side_effect=lookup)
    write = AsyncMock()
    management.directory.scope_management = ScopeManagement(
        create=write, rename=write, grant=write, revoke=write, list_grants=read
    )
    root = {"provider": "teams", "scopeType": "team", "scopeId": "engineering"}
    leaf = {"provider": "teams", "scopeType": "user", "scopeId": "avery"}

    def session(*segments):
        principal = _admin_user().model_copy(update={"token_use": "runtime_session", "runtime_scope_path": segments})
        app_dependency_overrides[get_current_principal] = lambda: principal

    for segments in ((root, leaf), (root,)):
        session(*segments)
        response = await management.client.post(_MANAGE + "/grants/list", json=_TARGET)
        assert response.status_code == 200, response.text
        assert response.json()["path"] == _TARGET["path"]
    session(root, leaf)
    sibling = [_ROOT, dict(_LEAF, scope_id="other")]
    for route, body in [
        ("grants/list", dict(_TARGET, path=sibling)),
        ("grants/grant", dict(_TARGET, path=sibling)),
        ("grants/revoke", dict(_TARGET, path=[dict(_ROOT, scope_id="other"), _LEAF])),
        ("rename", {"path": [_ROOT], "name": "Changed", "revision": 1}),
        ("create", {"provider_id": "teams", "level": "team", "parent_path": [], "name": "New"}),
        ("create", {"provider_id": "teams", "level": "user", "parent_path": [_ROOT], "name": "New"}),
    ]:
        response = await management.client.post(f"{_MANAGE}/{route}", json=body)
        assert (response.status_code, response.json()["code"]) == (403, "scope_session_hierarchy_forbidden")
    for segments in ((), (root, {}), (root, dict(leaf, scopeId=" avery"))):
        session(*segments)
        response = await management.client.post(_MANAGE + "/grants/list", json=_TARGET)
        assert (response.status_code, response.json()["code"]) == (403, "scope_session_hierarchy_forbidden")
    assert resolve.await_count == read.await_count == 2
    write.assert_not_awaited()
    management.audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_ancestor_allows_only_inspection_and_removal(management):
    _accepting_resolver(disabled=True)
    blocked = AsyncMock()
    management.directory.scope_management = ScopeManagement(
        create=blocked,
        rename=blocked,
        grant=blocked,
        list_grants=AsyncMock(
            return_value=ScopeGrantList.model_validate(
                dict(_TARGET, tenant_name="tenant_a", direct=True, inherited_from=[], truncated=False)
            )
        ),
        revoke=AsyncMock(
            return_value=ScopeGrantChange.model_validate(
                dict(_TARGET, tenant_name="tenant_a", direct=False, changed=True)
            )
        ),
    )
    for route, body in [
        ("create", {"provider_id": "teams", "level": "user", "parent_path": [_ROOT], "name": "New"}),
        ("rename", {"path": _TARGET["path"], "revision": 1, "name": "New"}),
        ("grants/grant", _TARGET),
    ]:
        response = await management.client.post(f"{_MANAGE}/{route}", json=body)
        assert (response.status_code, response.json()["code"]) == (400, "scope_path_invalid")
    blocked.assert_not_awaited()
    management.audit.assert_not_awaited()
    for route, direct in [("list", True), ("revoke", False)]:
        response = await management.client.post(f"{_MANAGE}/grants/{route}", json=_TARGET)
        assert response.status_code == 200, response.text
        assert response.json()["direct"] is direct


@pytest.mark.asyncio
async def test_extension_settings_save_requires_admin_before_reading_secrets(
    scope_api_client, app_dependency_overrides
):
    app_dependency_overrides[get_current_principal] = lambda: _admin_user().model_copy(
        update={"token_scopes": ("agentflow:invoke",)}
    )
    response = await scope_api_client.client.patch(
        "/api/v1/admin/scopes/extension-settings",
        json={"section": "demo", "version": 0, "changes": {"key": "write-only-example"}},
    )
    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"
    assert "write-only-example" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "PATCH"])
async def test_settings_runtime_session_is_confined_before_resolution_or_body(
    method, scope_api_client, app_dependency_overrides, monkeypatch
):
    resolve = _accepting_resolver()
    root = {"provider": "teams", "scopeType": "team", "scopeId": "engineering"}
    leaf = {"provider": "teams", "scopeType": "user", "scopeId": "avery"}
    monkeypatch.setattr(admin_scopes, "describe_settings", AsyncMock(return_value={"version": 0, "sections": []}))
    monkeypatch.setattr(admin_scopes, "sections", lambda: {"demo": object()})
    monkeypatch.setattr(admin_scopes, "save_settings", AsyncMock(return_value=1))

    def session(*segments):
        principal = _admin_user().model_copy(update={"token_use": "runtime_session", "runtime_scope_path": segments})
        app_dependency_overrides[get_current_principal] = lambda: principal

    url = "/api/v1/admin/scopes/extension-settings"
    path = ["team:engineering", "user:avery"]
    session(root, leaf)
    for target in ([], path[:1], [path[0], "user:other"]):
        params = {"provider_id": "teams", "path": target} if target else {}
        response = await scope_api_client.client.request(method, url, params=params, content=b"invalid")
        assert (response.status_code, response.json().get("code")) == (403, "scope_session_hierarchy_forbidden")
    resolve.assert_not_awaited()
    for prefix in ((root,), (root, leaf)):
        session(*prefix)
        response = await scope_api_client.client.request(
            method,
            url,
            params={"provider_id": "teams", "path": path},
            json={"section": "demo", "version": 0, "changes": {}},
        )
        assert response.status_code == 200, response.text
    assert resolve.await_count == 2


@pytest.mark.asyncio
async def test_runtime_session_cannot_clear_settings_through_sibling_override(
    scope_api_client, app_dependency_overrides, monkeypatch
):
    resolve = _accepting_resolver()
    root = {"provider": "teams", "scopeType": "team", "scopeId": "engineering"}
    leaf = {"provider": "teams", "scopeType": "user", "scopeId": "avery"}
    principal = _admin_user().model_copy(update={"token_use": "runtime_session", "runtime_scope_path": (root, leaf)})
    app_dependency_overrides[get_current_principal] = lambda: principal
    monkeypatch.setattr(
        admin_scopes, "sections", lambda: {"demo": SimpleNamespace(definition=SimpleNamespace(allow_scopes=True))}
    )
    url = "/api/v1/admin/scopes/overrides"

    async def clear(user):
        return await scope_api_client.client.delete(
            url,
            params={
                "provider_id": "teams",
                "scope_type": "user",
                "scope_id": user,
                "path": ["team:engineering", f"user:{user}"],
            },
        )

    response = await clear("other")
    assert (response.status_code, response.json().get("code")) == (403, "scope_session_hierarchy_forbidden")
    resolve.assert_not_awaited()
    assert (await clear("avery")).status_code == 200
