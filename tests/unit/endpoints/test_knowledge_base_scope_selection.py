from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.api_errors import ApiError
from app.endpoints.knowledge_bases import authorization
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE
from framework.plugins.contracts import ScopeRef
from framework.services.knowledge_base_scope_service import knowledge_base_scope_allows
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/knowledge-bases",
            "headers": [
                (b"x-agentflow-scope-provider", b"fabrikam"),
                (b"x-agentflow-scope-type", b"hq"),
                (b"x-agentflow-scope-id", b"hq-1"),
                (
                    b"x-agentflow-scope-path",
                    b'[{"provider":"fabrikam","scopeType":"product","scopeId":"product-1"},'
                    b'{"provider":"fabrikam","scopeType":"hq","scopeId":"hq-1"}]',
                ),
            ],
        }
    )


def _unscoped_request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/knowledge-bases",
            "headers": [],
        }
    )


def _admin_principal(**updates):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|scope-admin"),
        email="scope-admin@example.com",
        tenant_name="tenant-a",
        token_scopes=("agentflow:admin",),
        **updates,
    )


@pytest.mark.asyncio
async def test_selected_kb_scope_uses_shared_verified_admin_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    product = ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-1")
    hq = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1")
    scope_path = SimpleNamespace(
        segments=(SimpleNamespace(ref=product), SimpleNamespace(ref=hq)),
    )
    resolve = AsyncMock(return_value=("fabrikam", scope_path))
    monkeypatch.setattr(authorization, "resolve_admin_scope_selection", resolve)
    request = _request()
    principal = _admin_principal()

    selected = await authorization.knowledge_base_owner_scope_path(request, principal)

    assert selected == (product, hq)
    resolve.assert_awaited_once_with(
        request,
        principal,
        scope_label="Knowledge base",
        admin_detail="Tenant admin permission required for scoped knowledge bases.",
    )


@pytest.mark.asyncio
async def test_selected_kb_scope_preserves_unscoped_tenant_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve = AsyncMock()
    monkeypatch.setattr(authorization, "resolve_admin_scope_selection", resolve)

    selected = await authorization.knowledge_base_owner_scope_path(_unscoped_request(), _admin_principal())

    assert selected is None
    resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_verified_execution_principal_remains_kb_scoped_without_headers() -> None:
    principal = _admin_principal(
        runtime_provider="fabrikam",
        runtime_scope_path=(
            {"provider": "fabrikam", "scopeType": "product", "scopeId": "product-1"},
            {"provider": "fabrikam", "scopeType": "hq", "scopeId": "hq-1"},
        ),
    )

    assert await authorization.knowledge_base_owner_scope_path(_unscoped_request(), principal) == (
        ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-1"),
        ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1"),
    )


@pytest.mark.asyncio
async def test_verified_execution_principal_rejects_a_scope_segment_without_its_provider() -> None:
    principal = _admin_principal(
        runtime_provider="fabrikam",
        runtime_scope_path=({"scopeType": "account", "scopeId": "account-1"},),
    )

    with pytest.raises(ApiError) as exc_info:
        await authorization.knowledge_base_owner_scope_path(_unscoped_request(), principal)

    assert exc_info.value.status_code == 403
    assert exc_info.value.body.message == "Knowledge-base scope is invalid."


@pytest.mark.asyncio
async def test_runtime_session_owner_boundary_allows_inherited_reads_but_only_local_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    product = ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-1")
    account = ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-1")
    principal = _admin_principal(
        token_use=RUNTIME_SESSION_TOKEN_USE,
        runtime_provider="fabrikam",
        runtime_scope_path=tuple(
            {"provider": ref.provider, "scopeType": ref.scope_type, "scopeId": ref.scope_id}
            for ref in (product, account)
        ),
    )
    monkeypatch.setattr(authorization, "ScopedConfigEffectiveService", pytest.fail)
    scope = await authorization.resolve_knowledge_base_scope(None, principal)
    sibling = ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-2")

    assert knowledge_base_scope_allows(scope, kb_id="kb-product", owner_scope=product, manage=False)
    assert not knowledge_base_scope_allows(scope, kb_id="kb-product", owner_scope=product, manage=True)
    assert knowledge_base_scope_allows(scope, kb_id="kb-account", owner_scope=account, manage=True)
    assert not knowledge_base_scope_allows(scope, kb_id="kb-sibling", owner_scope=sibling, manage=False)
    assert not knowledge_base_scope_allows(scope, kb_id="kb-ownerless", owner_scope=None, manage=False)


@pytest.mark.asyncio
async def test_runtime_session_creation_uses_signed_leaf_owner() -> None:
    account = ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-1")
    principal = _admin_principal(
        token_use=RUNTIME_SESSION_TOKEN_USE,
        runtime_provider="fabrikam",
        runtime_scope_path=(
            {"provider": account.provider, "scopeType": account.scope_type, "scopeId": account.scope_id},
        ),
    )

    selected, scoped_principal = await authorization.selected_knowledge_base_operation_scope(
        _unscoped_request(), principal
    )

    assert selected == (account,)
    assert scoped_principal is principal


@pytest.mark.asyncio
async def test_selected_kb_creation_scope_binds_matching_budget_context(monkeypatch: pytest.MonkeyPatch) -> None:
    product = ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-1")
    hq = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1")
    scope_path = SimpleNamespace(segments=(SimpleNamespace(ref=product), SimpleNamespace(ref=hq)))
    monkeypatch.setattr(
        authorization,
        "resolve_admin_scope_selection",
        AsyncMock(return_value=("fabrikam", scope_path)),
    )
    budget_context = SimpleNamespace(policy_template_id="fabrikam-unscoped-tenant")
    resolve_budget = AsyncMock(return_value=budget_context)
    monkeypatch.setattr(authorization, "resolve_budget_context", resolve_budget)
    plugin_principal = object()
    monkeypatch.setattr(authorization, "to_plugin_auth_principal", lambda _principal: plugin_principal)
    monkeypatch.setattr(
        authorization,
        "principal_with_verified_scope",
        lambda principal, **_kwargs: principal.model_copy(update={"runtime_provider": "fabrikam"}),
    )

    class _Principal:
        tenant_name = "tenant-a"
        token_use = None

        def __init__(self, values: dict[str, object] | None = None) -> None:
            self.values = values or {}

        def model_copy(self, *, update: dict[str, object]):
            return _Principal({**self.values, **update})

    principal = _Principal()
    selected, scoped_principal = await authorization.selected_knowledge_base_operation_scope(  # type: ignore[arg-type]
        _request(), principal
    )

    assert selected == (product, hq)
    assert scoped_principal.values["runtime_budget_context"] is budget_context
    resolve_budget.assert_awaited_once_with(
        principal=plugin_principal,
        tenant_name="tenant-a",
        scope_path=scope_path,
    )


@pytest.mark.asyncio
async def test_selected_scope_rejects_kb_bound_only_outside_effective_path(monkeypatch: pytest.MonkeyPatch) -> None:
    selected_path = (
        ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-1"),
        ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1"),
        ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-b"),
    )
    monkeypatch.setattr(authorization, "knowledge_base_owner_scope_path", AsyncMock(return_value=selected_path))

    class _EffectiveService:
        async def get_effective_config(self, **_kwargs):
            return SimpleNamespace(effective_resource_bindings=[])

    monkeypatch.setattr(authorization, "ScopedConfigEffectiveService", _EffectiveService)
    scope = await authorization.resolve_knowledge_base_scope(_request(), _admin_principal())

    assert not knowledge_base_scope_allows(
        scope,
        kb_id="kb-loca",
        owner_scope=ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),
        manage=False,
    )


@pytest.mark.asyncio
async def test_selected_scope_allows_inherited_owner_but_denies_unknown_legacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected_path = (ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-b"),)
    owner_path = AsyncMock(return_value=selected_path)
    monkeypatch.setattr(authorization, "knowledge_base_owner_scope_path", owner_path)
    effective_bindings: list[SimpleNamespace] = []

    class _EffectiveService:
        async def get_effective_config(self, **_kwargs):
            return SimpleNamespace(effective_resource_bindings=effective_bindings)

    monkeypatch.setattr(authorization, "ScopedConfigEffectiveService", _EffectiveService)

    scope = await authorization.resolve_knowledge_base_scope(_request(), _admin_principal())
    assert not knowledge_base_scope_allows(scope, kb_id="kb-legacy", owner_scope=None, manage=False)

    effective_bindings.append(
        SimpleNamespace(
            provider="fabrikam",
            scope_type="product",
            scope_id="product-1",
            resource_type="knowledge_base",
            resource_id="kb-parent",
        )
    )
    parent_owner = ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-1")
    selected_path = (
        parent_owner,
        ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-b"),
    )
    owner_path.return_value = selected_path
    scope = await authorization.resolve_knowledge_base_scope(_request(), _admin_principal())
    assert knowledge_base_scope_allows(scope, kb_id="kb-parent", owner_scope=parent_owner, manage=False)
    assert not knowledge_base_scope_allows(scope, kb_id="kb-parent", owner_scope=parent_owner, manage=True)
    assert not knowledge_base_scope_allows(scope, kb_id="kb-legacy", owner_scope=None, manage=True)
    assert knowledge_base_scope_allows(scope, kb_id="kb-locally-disabled", owner_scope=selected_path[-1], manage=True)


@pytest.mark.asyncio
async def test_omitted_scope_addresses_only_ownerless_legacy_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = await authorization.resolve_knowledge_base_scope(_unscoped_request(), _admin_principal())

    assert scope is None
    assert knowledge_base_scope_allows(scope, kb_id="kb-legacy", owner_scope=None, manage=False)
    assert not knowledge_base_scope_allows(
        scope,
        kb_id="kb-scoped",
        owner_scope=ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-1"),
        manage=False,
    )


@pytest.mark.asyncio
async def test_prepared_scope_access_reuses_one_effective_config_for_fanout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1")
    monkeypatch.setattr(authorization, "knowledge_base_owner_scope_path", AsyncMock(return_value=(owner,)))
    calls = 0

    class _EffectiveService:
        async def get_effective_config(self, **_kwargs):
            nonlocal calls
            calls += 1
            return SimpleNamespace(
                effective_resource_bindings=[
                    SimpleNamespace(
                        provider="fabrikam",
                        scope_type="hq",
                        scope_id="hq-1",
                        resource_type="knowledge_base",
                        resource_id=kb_id,
                    )
                    for kb_id in ("kb-1", "kb-2")
                ]
            )

    monkeypatch.setattr(authorization, "ScopedConfigEffectiveService", _EffectiveService)
    request = _request()

    principal = _admin_principal()

    await authorization.resolve_knowledge_base_scope(request, principal)
    for kb_id in ("kb-1", "kb-2"):
        scope = await authorization.resolve_knowledge_base_scope(request, principal)
        assert knowledge_base_scope_allows(scope, kb_id=kb_id, owner_scope=owner, manage=False)
    assert calls == 1


@pytest.mark.asyncio
async def test_real_authorization_helper_returns_404_for_sibling_bound_kb(monkeypatch: pytest.MonkeyPatch) -> None:
    product = ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-1")
    hq = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1")
    scope_path = SimpleNamespace(segments=(SimpleNamespace(ref=product), SimpleNamespace(ref=hq)))
    monkeypatch.setattr(
        authorization,
        "resolve_admin_scope_selection",
        AsyncMock(return_value=("fabrikam", scope_path)),
    )
    monkeypatch.setattr(
        authorization,
        "load_knowledge_base_for_runtime",
        AsyncMock(
            return_value=SimpleNamespace(
                id="kb-sibling",
                name="Sibling",
                available=True,
                is_public=False,
                created_by_user_id=None,
                owner_scope=ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-2"),
            )
        ),
    )

    class _EffectiveService:
        async def get_effective_config(self, **_kwargs):
            return SimpleNamespace(effective_resource_bindings=[])

    monkeypatch.setattr(authorization, "ScopedConfigEffectiveService", _EffectiveService)
    monkeypatch.setattr(authorization, "_is_tenant_admin", AsyncMock(return_value=True))
    monkeypatch.setattr(authorization, "runtime_resource_is_enabled", lambda *_args, **_kwargs: True)

    with pytest.raises(ApiError) as exc_info:
        await authorization.get_authorized_kb_from_database(
            "kb-sibling",
            _admin_principal(),
            request=_request(),
        )

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_runtime_session_direct_id_enforces_owner_before_public_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-1")
    principal = _admin_principal(
        token_use=RUNTIME_SESSION_TOKEN_USE,
        runtime_provider="fabrikam",
        runtime_scope_path=({"provider": "fabrikam", "scopeType": "account", "scopeId": "account-1"},),
    )
    monkeypatch.setattr(
        authorization,
        "load_knowledge_base_for_runtime",
        AsyncMock(
            return_value=SimpleNamespace(
                id="kb-sibling",
                name="Sibling",
                available=True,
                is_public=True,
                created_by_user_id=None,
                owner_scope=ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-2"),
            )
        ),
    )
    monkeypatch.setattr(authorization, "_is_tenant_admin", AsyncMock(return_value=True))
    monkeypatch.setattr(authorization, "runtime_resource_is_enabled", lambda *_args, **_kwargs: True)

    with pytest.raises(ApiError) as exc_info:
        await authorization.get_authorized_kb_from_database(
            "kb-sibling",
            principal,
            request=None,
        )

    assert exc_info.value.status_code == 404

    authorization.load_knowledge_base_for_runtime.return_value.owner_scope = account
    assert (
        await authorization.get_authorized_kb_from_database(
            "kb-local",
            principal,
            request=None,
        )
    ).owner_scope == account
