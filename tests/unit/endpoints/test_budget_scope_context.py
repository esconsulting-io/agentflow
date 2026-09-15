from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
import httpx
import pytest
from starlette.requests import Request

from app.endpoints import admin_scopes, budget
from framework.budget import BudgetContext, BudgetSubject
from framework.identity.principal import AuthenticatedPrincipal, PrincipalRef
from framework.plugins.contracts import ScopeOption, ScopePath, ScopeRef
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


def _request(*, scope_type: str | None = None, scope_id: str | None = None) -> Request:
    headers: list[tuple[bytes, bytes]] = []
    if scope_type is not None and scope_id is not None:
        headers = [
            (b"x-agentflow-scope-provider", b"xplor"),
            (b"x-agentflow-scope-type", scope_type.encode()),
            (b"x-agentflow-scope-id", scope_id.encode()),
        ]
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers})


class _Resolver:
    def __init__(self) -> None:
        self.validated = False

    async def resolve_scope_path(self, *, principal, scope):
        _ = principal
        product = ScopeOption(
            ref=ScopeRef(provider="xplor", scope_type="product", scope_id="product-a"),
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
    monkeypatch.setattr(budget.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "xplor")
    monkeypatch.setattr(budget.plugin_registry, "get_scope_resolver", lambda _provider: resolver)

    async def resolve_context(*, principal, tenant_name, scope_path):
        assert principal.subject == "local-admin"
        assert tenant_name == "tenant-a"
        assert scope_path is not None
        assert scope_path.leaf.scope_id == "account-a"
        return BudgetContext(
            provider="xplor",
            primarySubject=BudgetSubject(
                provider="xplor",
                subjectType="account",
                subjectId="account-a",
            ),
            policyTemplateId="xplor-independent-account",
        )

    monkeypatch.setattr(budget, "resolve_budget_context", resolve_context)

    resolved = await budget._resolve_scoped_budget_principal(
        _request(scope_type="account", scope_id="account-a"),
        _principal(),
    )

    assert resolver.validated is True
    assert resolved.runtime_budget_context is not None
    assert resolved.runtime_budget_context.primary_subject.subject_id == "account-a"
    assert resolved.runtime_scope_path[-1]["scopeId"] == "account-a"


async def test_unselected_admin_scope_keeps_tenant_budget_context() -> None:
    principal = _principal()

    resolved = await budget._resolve_scoped_budget_principal(_request(), principal)

    assert resolved is principal


async def test_admin_execution_uses_verified_selected_funder(monkeypatch) -> None:
    from app.endpoints import execution_principal

    resolver = _Resolver()
    monkeypatch.setattr(budget.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "xplor")
    monkeypatch.setattr(budget.plugin_registry, "get_scope_resolver", lambda _provider: resolver)
    context = BudgetContext(
        provider="xplor",
        primarySubject=BudgetSubject(provider="xplor", subjectType="account", subjectId="account-a"),
        policyTemplateId="xplor-independent-account",
    )
    monkeypatch.setattr(budget, "resolve_budget_context", AsyncMock(return_value=context))
    resolved = await execution_principal.get_execution_principal(
        _request(scope_type="account", scope_id="account-a"), _principal()
    )
    assert resolver.validated
    assert resolved.runtime_budget_context == context
    assert resolved.runtime_scope_path[-1]["scopeId"] == "account-a"


async def test_execution_without_selection_preserves_principal() -> None:
    from app.endpoints.execution_principal import get_execution_principal

    principal = _principal()
    assert await get_execution_principal(_request(), principal) is principal


async def test_runtime_execution_cannot_replace_sealed_scope() -> None:
    from app.endpoints.execution_principal import get_execution_principal

    principal = _principal().model_copy(update={"token_use": "runtime_session"})
    with pytest.raises(HTTPException) as exc:
        await get_execution_principal(_request(scope_type="account", scope_id="other-account"), principal)
    assert exc.value.status_code == 403


@pytest.mark.parametrize("scope_type,subject_type", [("account", "account"), ("hq", "hq_pool")])
async def test_admin_chat_http_passes_selected_budget_to_execution(monkeypatch, scope_type, subject_type):
    from app.endpoints import execution

    scope_id = "1124771e-bf16-4bad-b00e-a08c21c3ec65"
    resolver = _Resolver()
    monkeypatch.setattr(budget.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "xplor")
    monkeypatch.setattr(budget.plugin_registry, "get_scope_resolver", lambda _provider: resolver)
    context = BudgetContext(
        provider="xplor",
        primarySubject=BudgetSubject(provider="xplor", subjectType=subject_type, subjectId=scope_id),
    )
    monkeypatch.setattr(budget, "resolve_budget_context", AsyncMock(return_value=context))
    execute = AsyncMock(return_value={"accepted": True})
    monkeypatch.setattr(execution, "_chat_with_agent_impl", execute)
    app = FastAPI()
    app.include_router(execution.router, prefix="/api/v1")
    app.dependency_overrides[execution.get_current_principal] = _principal
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/agent/agent-1/chat",
            headers={
                "x-agentflow-scope-provider": "xplor",
                "x-agentflow-scope-type": scope_type,
                "x-agentflow-scope-id": scope_id,
            },
            json={"message": "hello", "message_id": "msg_admin_budget_qa", "stream": False},
        )
    assert response.status_code == 200, response.text
    assert response.json() == {"accepted": True}
    assert execute.await_args.kwargs["current_user"].runtime_budget_context == context
    assert resolver.validated


async def test_nonadmin_cannot_resolve_selected_budget_scope(monkeypatch) -> None:
    def forbidden_lookup(_provider):
        raise AssertionError("non-admin reached scope provider")

    monkeypatch.setattr(budget.plugin_registry, "get_scope_resolver", forbidden_lookup)
    with pytest.raises(HTTPException) as exc:
        await budget._resolve_scoped_budget_principal(
            _request(scope_type="account", scope_id="account-a"),
            authenticated_principal_fixture(user_id="viewer", tenant_name="tenant-a", token_scopes=[]),
        )
    assert exc.value.status_code == 403
    assert exc.value.detail == "Tenant admin permission required for budget settings."


@pytest.mark.parametrize("entry", ["budget", "execution", "mutation", "mutation_resolved"])
@pytest.mark.parametrize("mapped_tenant", ["tenant-a", "tenant-b", None])
async def test_selected_scope_must_map_to_authenticated_tenant(monkeypatch, entry, mapped_tenant):
    from app.endpoints.principal_guards import settings
    from framework.plugins.principal_adapter import to_plugin_auth_principal

    monkeypatch.setattr(settings, "DEV_AUTH_BYPASS", False)
    resolver = _Resolver()
    monkeypatch.setattr(budget.config_settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "xplor")
    monkeypatch.setattr(budget.config_settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "xplor")
    monkeypatch.setattr(budget.plugin_registry, "get_scope_resolver", lambda _provider: resolver)
    mapping = AsyncMock(return_value=None if mapped_tenant is None else SimpleNamespace(tenant_name=mapped_tenant))
    monkeypatch.setattr(
        budget.plugin_registry,
        "get_tenant_mapping_provider",
        lambda _provider: SimpleNamespace(resolve_tenant_mapping=mapping),
    )
    context = AsyncMock(return_value=None)
    monkeypatch.setattr(budget, "resolve_budget_context", context)
    principal = authenticated_principal_fixture(
        user_id="admin", tenant_name="tenant-a", token_scopes=["agentflow:admin"]
    )

    async def invoke():
        if entry == "execution":
            from app.endpoints.execution_principal import get_execution_principal

            return await get_execution_principal(_request(scope_type="account", scope_id="account-a"), principal)
        if entry == "budget":
            return await budget._resolve_scoped_budget_principal(
                _request(scope_type="account", scope_id="account-a"), principal
            )
        return await admin_scopes._require_resolved_scope_leaf(
            provider_id="xplor",
            scope_type="account",
            scope_id="account-a",
            principal=to_plugin_auth_principal(principal),
            asserted_path=[
                ScopeRef(provider="xplor", scope_type="product", scope_id="product-a"),
                ScopeRef(provider="xplor", scope_type="account", scope_id="account-a"),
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
    assert mapping.await_args.kwargs["scope"] == ScopeRef(provider="xplor", scope_type="product", scope_id="product-a")
