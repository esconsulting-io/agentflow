from __future__ import annotations

from starlette.requests import Request

from app.endpoints import budget
from framework.budget import BudgetContext, BudgetSubject
from framework.identity.principal import AuthenticatedPrincipal, PrincipalRef
from framework.plugins.contracts import ScopeOption, ScopePath, ScopeRef


def _principal() -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        identity=PrincipalRef(
            provider="agentflow-dev",
            issuer="agentflow://local-development",
            subject="local-admin",
            kind="human",
        ),
        tenant_name="tenant-a",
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
