from __future__ import annotations

from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
import httpx
import pytest
from starlette.requests import Request

from agentflow_core.app.endpoints import admin_scopes, budget, execution as execution_routes, scope_selection, usage
from agentflow_core.budget import BudgetContext, BudgetSubject
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.execution.scoped_runtime import runtime_resource_decisions
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.contracts import ScopeOption, ScopePath, ScopeRef
from agentflow_core.scoping.scoped_config_effective_service import (
    EffectiveResourceDecision,
    EffectiveScopedConfig,
    ScopedConfigEffectiveService,
)
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture


def _principal() -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        identity=PrincipalRef(
            provider="agentflow-dev",
            issuer="agentflow://local-development",
            subject="local-admin",
            kind="human",
        ),
        tenant_name="tenant-a",
        token_scopes=["agentflow:admin"],
    )


def _effective_policy(provider, path, count=0) -> EffectiveScopedConfig:
    return EffectiveScopedConfig(
        provider=provider,
        path=tuple(path),
        config={"settings": {"capabilities": {"memoryEnabled": False}}},
        sources=(),
        resource_bindings=(),
        effective_resource_bindings=(),
        resource_binding_sources=(),
        resource_decisions=tuple(
            EffectiveResourceDecision(
                version="v1",
                resource_type="integration",
                resource_id=f"qa-api-{index}",
                strategy="enablement",
                binding_action="remove",
                enabled=False,
                binding_document={},
                source_type="local",
                provider=provider,
                scope_type=path[-1].scope_type,
                scope_id=path[-1].scope_id,
                binding_id=None,
            )
            for index in range(count)
        ),
    )


@pytest.fixture(autouse=True)
def selected_policy_store(monkeypatch):
    loader = AsyncMock(side_effect=lambda *, provider, path: _effective_policy(provider, path))
    monkeypatch.setattr(ScopedConfigEffectiveService, "get_effective_config", loader)
    return loader


def _request(
    *,
    scope_type: str | None = None,
    scope_id: str | None = None,
    asserted_path: list[object] | None = None,
) -> Request:
    headers: list[tuple[bytes, bytes]] = []
    if scope_type is not None and scope_id is not None:
        headers = [
            (b"x-agentflow-scope-provider", b"fabrikam"),
            (b"x-agentflow-scope-type", scope_type.encode()),
            (b"x-agentflow-scope-id", scope_id.encode()),
        ]
        if asserted_path is not None:
            headers.append((b"x-agentflow-scope-path", json.dumps(asserted_path).encode()))
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers})


class _Resolver:
    def __init__(self) -> None:
        self.validated = False

    async def resolve_scope_path(self, *, principal, scope):
        _ = principal
        product = ScopeOption(
            ref=ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-a"),
            display_name="Product A",
        )
        account = ScopeOption(
            ref=scope,
            display_name="Account A",
            parent_ref=product.ref,
        )
        return ScopePath(segments=(product, account))

    async def resolve_validated_scope_path(self, *, principal, path):
        _ = principal
        self.validated = True
        return ScopePath(
            segments=(
                ScopeOption(ref=path[0], display_name="Product A"),
                ScopeOption(ref=path[1], display_name="Account A", parent_ref=path[0]),
            )
        )


async def test_selected_admin_scope_resolves_trusted_budget_context(monkeypatch) -> None:
    resolver = _Resolver()
    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fabrikam")
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _provider: resolver)

    async def resolve_context(*, principal, tenant_name, scope_path):
        assert principal.subject == "local-admin"
        assert tenant_name == "tenant-a"
        assert scope_path is not None
        assert scope_path.leaf.scope_id == "account-a"
        return BudgetContext(
            provider="fabrikam",
            primarySubject=BudgetSubject(
                provider="fabrikam",
                subjectType="account",
                subjectId="account-a",
            ),
            policyTemplateId="fabrikam-independent-account",
        )

    monkeypatch.setattr(scope_selection, "resolve_budget_context", resolve_context)

    resolved = await budget.resolve_scoped_budget_principal(
        _request(scope_type="account", scope_id="account-a"),
        _principal(),
    )

    assert resolver.validated is True
    assert resolved.runtime_budget_context is not None
    assert resolved.runtime_budget_context.primary_subject.subject_id == "account-a"
    assert resolved.runtime_scope_path[-1]["scopeId"] == "account-a"


async def test_unselected_admin_scope_keeps_tenant_budget_context() -> None:
    principal = _principal()

    resolved = await budget.resolve_scoped_budget_principal(_request(), principal)

    assert resolved is principal


@pytest.mark.parametrize("resource_count", [1, 25])
async def test_admin_execution_uses_verified_selected_funder_and_policy(
    monkeypatch, selected_policy_store, resource_count
) -> None:
    from agentflow_core.app.endpoints import execution_principal

    resolver = _Resolver()
    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fabrikam")
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _provider: resolver)
    context = BudgetContext(
        provider="fabrikam",
        primarySubject=BudgetSubject(provider="fabrikam", subjectType="account", subjectId="account-a"),
        policyTemplateId="fabrikam-independent-account",
    )
    monkeypatch.setattr(scope_selection, "resolve_budget_context", AsyncMock(return_value=context))

    def load_policy(*, provider, path):
        assert get_current_tenant() == "tenant-a"
        return _effective_policy(provider, path, resource_count)

    selected_policy_store.side_effect = load_policy
    resolved = await execution_principal.get_execution_principal(
        _request(scope_type="account", scope_id="account-a"), _principal()
    )
    assert resolver.validated
    assert resolved.runtime_budget_context == context
    assert resolved.runtime_scope_path[-1]["scopeId"] == "account-a"
    assert resolved.runtime_effective_config == {"settings": {"capabilities": {"memoryEnabled": False}}}
    decisions = runtime_resource_decisions(resolved)
    assert len(decisions) == resource_count
    assert all(decision.enabled is False for decision in decisions.values())
    selected_policy_store.assert_awaited_once_with(
        provider="fabrikam",
        path=(
            ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-a"),
            ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),
        ),
    )


@pytest.mark.parametrize("missing_policy", [False, True])
async def test_selected_execution_fails_closed_when_policy_cannot_be_loaded(
    monkeypatch, selected_policy_store, missing_policy
) -> None:
    from agentflow_core.app.endpoints import execution_principal

    resolver = _Resolver()
    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fabrikam")
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _provider: resolver)
    context = BudgetContext(
        provider="fabrikam",
        primarySubject=BudgetSubject(provider="fabrikam", subjectType="account", subjectId="account-a"),
    )
    monkeypatch.setattr(scope_selection, "resolve_budget_context", AsyncMock(return_value=context))
    selected_policy_store.side_effect = None if missing_policy else RuntimeError("storage unavailable")
    selected_policy_store.return_value = None
    with pytest.raises(HTTPException) as exc:
        await execution_principal.get_execution_principal(
            _request(scope_type="account", scope_id="account-a"), _principal()
        )
    assert exc.value.status_code == 503
    assert exc.value.detail == "Selected runtime policy could not be resolved."
    selected_policy_store.assert_awaited_once()


async def test_admin_personal_scope_verification_does_not_resolve_budget(monkeypatch) -> None:
    from agentflow_core.app.endpoints import execution_principal

    resolver = _Resolver()
    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fabrikam")
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _provider: resolver)
    resolve_context = AsyncMock(side_effect=AssertionError("personal resources must not resolve budget context"))
    monkeypatch.setattr(scope_selection, "resolve_budget_context", resolve_context)

    resolved = await execution_principal.get_scoped_personal_principal(
        _request(scope_type="account", scope_id="account-a"), _principal()
    )

    assert resolver.validated
    assert resolved.runtime_budget_context is None
    assert resolved.runtime_scope_path[-1]["scopeId"] == "account-a"
    resolve_context.assert_not_awaited()


async def test_nonadmin_personal_scope_is_limited_to_signed_account_claim(monkeypatch) -> None:
    from agentflow_core.app.endpoints import execution_principal

    resolver = _Resolver()
    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fabrikam")
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _provider: resolver)
    principal = authenticated_principal_fixture(
        user_id="viewer",
        tenant_name="tenant-a",
        token_scopes=[],
        account_id="account-a",
    )

    resolved = await execution_principal.get_scoped_personal_principal(
        _request(scope_type="account", scope_id="account-a"), principal
    )

    assert resolver.validated
    assert resolved.runtime_scope_path[-1]["scopeId"] == "account-a"


async def test_nonadmin_personal_scope_rejects_sibling_before_resolution(monkeypatch) -> None:
    from agentflow_core.app.endpoints import execution_principal

    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fabrikam")
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _: _Resolver())
    principal = authenticated_principal_fixture(
        user_id="viewer",
        tenant_name="tenant-a",
        token_scopes=[],
        account_id="account-a",
    )

    with pytest.raises(HTTPException) as exc:
        await execution_principal.get_scoped_personal_principal(
            _request(scope_type="account", scope_id="account-b"), principal
        )

    assert exc.value.status_code == 403
    assert exc.value.detail == "Selected scope does not match the authenticated account."


async def test_nonadmin_personal_scope_rejects_matching_id_with_hq_type_before_resolution(monkeypatch) -> None:
    from agentflow_core.app.endpoints import execution_principal

    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fabrikam")
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _: _Resolver())
    principal = authenticated_principal_fixture(
        user_id="viewer",
        tenant_name="tenant-a",
        token_scopes=[],
        account_id="account-a",
    )

    with pytest.raises(HTTPException) as exc:
        await execution_principal.get_scoped_personal_principal(
            _request(scope_type="hq", scope_id="account-a"), principal
        )

    assert exc.value.status_code == 403
    assert exc.value.detail == "Selected scope type is not supported for personal resources."


async def test_admin_personal_scope_rejects_non_account_or_hq_type_before_resolution(monkeypatch) -> None:
    from agentflow_core.app.endpoints import execution_principal

    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fabrikam")
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _: _Resolver())

    with pytest.raises(HTTPException) as exc:
        await execution_principal.get_scoped_personal_principal(
            _request(scope_type="product", scope_id="product-a"), _principal()
        )

    assert exc.value.status_code == 403
    assert exc.value.detail == "Selected scope type is not supported for personal resources."


async def test_nonadmin_personal_scope_requires_signed_account_claim(monkeypatch) -> None:
    from agentflow_core.app.endpoints import execution_principal

    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fabrikam")
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _: _Resolver())
    principal = authenticated_principal_fixture(
        user_id="viewer",
        tenant_name="tenant-a",
        token_scopes=[],
    )

    with pytest.raises(HTTPException) as exc:
        await execution_principal.get_scoped_personal_principal(
            _request(scope_type="account", scope_id="account-a"), principal
        )

    assert exc.value.status_code == 403
    assert exc.value.detail == "Selected scope requires a signed account claim."


async def test_admin_personal_scope_errors_do_not_use_budget_wording() -> None:
    from agentflow_core.app.endpoints.execution_principal import get_scoped_personal_principal

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"x-agentflow-scope-provider", b"fabrikam")],
        }
    )
    with pytest.raises(HTTPException) as exc:
        await get_scoped_personal_principal(request, _principal())

    assert exc.value.status_code == 403
    assert exc.value.detail == "Selected scope headers must identify one complete selected scope."


async def test_selected_scope_headers_reject_padded_values_before_provider_lookup(monkeypatch) -> None:
    from agentflow_core.app.endpoints.execution_principal import get_scoped_personal_principal

    def forbidden_lookup(_provider):
        raise AssertionError("padded scope header reached scope provider")

    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", forbidden_lookup)
    principal = authenticated_principal_fixture(
        user_id="viewer",
        tenant_name="tenant-a",
        token_scopes=[],
        account_id="account-a",
    )

    with pytest.raises(HTTPException) as exc:
        await get_scoped_personal_principal(_request(scope_type=" account", scope_id="account-a"), principal)

    assert exc.value.status_code == 403
    assert exc.value.detail == "Selected scope headers are invalid."


@pytest.mark.parametrize(
    "segment",
    [
        {"provider": "fabrikam", "scope_type": "account", "scope_id": "account-a"},
        {"provider": "fabrikam", "scopeType": "account", "scopeId": "account-a", "extra": True},
        {"provider": "fabrikam", "scopeType": "account", "scopeId": 7},
        {"provider": "fabrikam", "scopeType": "account ", "scopeId": "account-a"},
    ],
)
async def test_asserted_scope_path_rejects_noncanonical_segments_before_provider_lookup(monkeypatch, segment) -> None:
    from agentflow_core.app.endpoints.execution_principal import get_scoped_personal_principal

    resolver = _Resolver()
    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fabrikam")
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _provider: resolver)

    with pytest.raises(HTTPException) as exc:
        await get_scoped_personal_principal(
            _request(scope_type="account", scope_id="account-a", asserted_path=[segment]), _principal()
        )

    assert exc.value.status_code == 403
    assert exc.value.detail == "Selected scope is invalid or no longer authorized."
    assert resolver.validated is False


async def test_execution_without_selection_preserves_principal() -> None:
    from agentflow_core.app.endpoints.execution_principal import get_execution_principal

    principal = _principal()
    assert await get_execution_principal(_request(), principal) is principal


async def test_runtime_execution_cannot_replace_sealed_scope() -> None:
    from agentflow_core.app.endpoints.execution_principal import get_execution_principal

    principal = _principal().model_copy(update={"token_use": "runtime_session"})
    with pytest.raises(HTTPException) as exc:
        await get_execution_principal(_request(scope_type="account", scope_id="other-account"), principal)
    assert exc.value.status_code == 403


async def test_runtime_personal_scope_cannot_replace_sealed_scope(monkeypatch) -> None:
    from agentflow_core.app.endpoints.execution_principal import get_scoped_personal_principal

    def forbidden_lookup(_provider):
        raise AssertionError("runtime override reached scope provider")

    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", forbidden_lookup)
    principal = _principal().model_copy(update={"token_use": "runtime_session"})

    with pytest.raises(HTTPException) as exc:
        await get_scoped_personal_principal(_request(scope_type="account", scope_id="other-account"), principal)

    assert exc.value.status_code == 403
    assert exc.value.detail == "Runtime session scope cannot be overridden by request headers."


@pytest.mark.parametrize("scope_type,subject_type", [("account", "account"), ("hq", "hq_pool")])
async def test_admin_chat_http_passes_selected_budget_to_execution(monkeypatch, scope_type, subject_type):

    scope_id = "1124771e-bf16-4bad-b00e-a08c21c3ec65"
    resolver = _Resolver()
    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fabrikam")
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _provider: resolver)
    context = BudgetContext(
        provider="fabrikam",
        primarySubject=BudgetSubject(provider="fabrikam", subjectType=subject_type, subjectId=scope_id),
    )
    monkeypatch.setattr(scope_selection, "resolve_budget_context", AsyncMock(return_value=context))
    execute = AsyncMock(return_value={"accepted": True})
    monkeypatch.setattr("agentflow_core.app.agent_chat_execution.execute_agent_chat", execute)
    app = FastAPI()
    app.include_router(execution_routes.router, prefix="/api/v1")
    app.dependency_overrides[execution_routes.get_current_principal] = _principal
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/agents/agent-1/chat",
            headers={
                "x-agentflow-scope-provider": "fabrikam",
                "x-agentflow-scope-type": scope_type,
                "x-agentflow-scope-id": scope_id,
            },
            json={"message": "hello", "message_id": "msg_admin_budget_qa", "stream": False},
        )
    assert response.status_code == 200, response.text
    assert response.json() == {"accepted": True}
    assert execute.await_args.kwargs["current_user"].runtime_budget_context == context
    assert execute.await_args.kwargs["current_user"].runtime_effective_config == {
        "settings": {"capabilities": {"memoryEnabled": False}},
    }
    assert resolver.validated


async def test_nonadmin_cannot_resolve_selected_budget_scope(monkeypatch) -> None:
    def forbidden_lookup(_provider):
        raise AssertionError("non-admin reached scope provider")

    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", forbidden_lookup)
    with pytest.raises(HTTPException) as exc:
        await budget.resolve_scoped_budget_principal(
            _request(scope_type="account", scope_id="account-a"),
            authenticated_principal_fixture(user_id="viewer", tenant_name="tenant-a", token_scopes=[]),
        )
    assert exc.value.status_code == 403
    assert exc.value.detail == "Tenant admin permission required for budget settings."


@pytest.mark.parametrize(
    "entry", ["budget", "execution", "mutation", "mutation_resolved", "diagnostics", "diagnostics_query"]
)
@pytest.mark.parametrize("mapped_tenant", ["tenant-a", "tenant-b", None])
async def test_selected_scope_must_map_to_authenticated_tenant(monkeypatch, entry, mapped_tenant):
    from agentflow_core.identity.plugin_adapter import to_plugin_auth_principal

    resolver = _Resolver()
    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "fabrikam")
    monkeypatch.setattr(scope_selection.config_settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "fabrikam")
    monkeypatch.setattr(scope_selection.plugin_registry, "get_scope_resolver", lambda _provider: resolver)
    mapping = AsyncMock(return_value=None if mapped_tenant is None else SimpleNamespace(tenant_name=mapped_tenant))
    monkeypatch.setattr(
        scope_selection.plugin_registry,
        "get_tenant_mapping_provider",
        lambda _provider: SimpleNamespace(resolve_tenant_mapping=mapping),
    )
    context = AsyncMock(return_value=None)
    monkeypatch.setattr(scope_selection, "resolve_budget_context", context)
    principal = authenticated_principal_fixture(
        user_id="admin", tenant_name="tenant-a", token_scopes=["agentflow:admin"]
    )

    async def invoke():
        if entry in {"diagnostics", "diagnostics_query"}:
            from datetime import datetime, timezone
            from decimal import Decimal

            from agentflow_core.plugins.budget_context import BudgetContext as RuntimeBudgetContext

            authorized_scopes: list[str] = []
            require_admin = usage.require_tenant_admin_principal

            async def require_scoped_admin(current_user, **kwargs):
                authorized_scopes.append(current_user.runtime_scope_path[-1]["scopeId"])
                return await require_admin(current_user, **kwargs)

            async def read_diagnostics(_session_factory, *, tenant, context, **_):
                assert tenant == "tenant-a"
                assert isinstance(context, RuntimeBudgetContext)
                fence = SimpleNamespace(
                    period_start=datetime(2026, 12, 1, tzinfo=timezone.utc),
                    generation=1,
                    policy_digest="digest",
                    cap_usd=Decimal(10),
                )
                return SimpleNamespace(
                    funder=SimpleNamespace(
                        fence=fence,
                        active_attempts=0,
                        settled_usd=Decimal(0),
                        reserved_usd=Decimal(0),
                        available_usd=Decimal(10),
                    ),
                    scope_key="scope-key",
                    observed_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
                    policy_id="default",
                    policy_version=1,
                    user_budget_enabled=False,
                    projection_revision="1",
                    principals=[],
                    next_cursor=None,
                )

            @asynccontextmanager
            async def session_factory():
                yield SimpleNamespace()

            monkeypatch.setattr(usage, "require_tenant_admin_principal", require_scoped_admin)
            monkeypatch.setattr(usage, "read_admission_diagnostics", read_diagnostics)
            monkeypatch.setattr(usage, "load_channel_principal_displays", AsyncMock(return_value={}))
            monkeypatch.setattr(
                usage, "get_database", AsyncMock(return_value=SimpleNamespace(async_session_factory=session_factory))
            )
            app = FastAPI()
            app.include_router(usage.router)
            app.dependency_overrides[scope_selection.get_current_user] = lambda: principal
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = (
                    await client.post(
                        "/admin/usage/enforcement-reconciliation/query",
                        headers=dict(_request(scope_type="account", scope_id="account-a").headers),
                        json={"user_ids": ["human"]},
                    )
                    if entry == "diagnostics_query"
                    else await client.get(
                        "/admin/usage/enforcement-reconciliation",
                        headers=dict(_request(scope_type="account", scope_id="account-a").headers),
                    )
                )
            if response.status_code != 200:
                raise HTTPException(status_code=response.status_code, detail=response.json()["detail"])
            assert authorized_scopes == ["account-a"]
            assert response.json()["tenant_name"] == "tenant-a"
            assert response.json()["scope_key"] == "scope-key"
            return
        if entry == "execution":
            from agentflow_core.app.endpoints.execution_principal import get_execution_principal

            return await get_execution_principal(_request(scope_type="account", scope_id="account-a"), principal)
        if entry == "budget":
            return await budget.resolve_scoped_budget_principal(
                _request(scope_type="account", scope_id="account-a"), principal
            )
        return await admin_scopes._require_resolved_scope_leaf(
            provider_id="fabrikam",
            scope_type="account",
            scope_id="account-a",
            principal=to_plugin_auth_principal(principal),
            asserted_path=[
                ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-a"),
                ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),
            ]
            if entry == "mutation"
            else None,
        )

    if mapped_tenant == "tenant-a":
        await invoke()
    else:
        with pytest.raises(HTTPException) as exc:
            await invoke()
        assert exc.value.status_code == 403
        assert exc.value.detail == "Selected scope is not mapped to the authenticated tenant."
        context.assert_not_awaited()
    mapping.assert_awaited_once()
    assert mapping.await_args.kwargs["scope"] == ScopeRef(
        provider="fabrikam", scope_type="product", scope_id="product-a"
    )
