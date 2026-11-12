from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest
from starlette.requests import Request

from app.endpoints.knowledge_bases import helpers
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE
from framework.plugins.contracts import ScopeRef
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
    monkeypatch.setattr(helpers, "resolve_admin_scope_selection", resolve)
    request = _request()
    principal = SimpleNamespace()

    selected = await helpers.selected_knowledge_base_scope_path(request, principal)  # type: ignore[arg-type]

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
    monkeypatch.setattr(helpers, "resolve_admin_scope_selection", resolve)

    selected = await helpers.selected_knowledge_base_scope_path(_unscoped_request(), SimpleNamespace())  # type: ignore[arg-type]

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

    assert await helpers.selected_knowledge_base_scope_path(_unscoped_request(), principal) == (
        ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-1"),
        ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1"),
    )


@pytest.mark.asyncio
async def test_verified_execution_principal_rejects_a_scope_segment_without_its_provider() -> None:
    principal = _admin_principal(
        runtime_provider="fabrikam",
        runtime_scope_path=({"scopeType": "account", "scopeId": "account-1"},),
    )

    with pytest.raises(HTTPException) as exc_info:
        await helpers.selected_knowledge_base_scope_path(_unscoped_request(), principal)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Knowledge-base scope is invalid."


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
    monkeypatch.setattr(helpers, "ScopedConfigEffectiveService", pytest.fail)

    assert await helpers.selected_scope_allows_knowledge_base(None, principal, "kb-product", owner_scope=product)
    assert not await helpers.selected_scope_allows_knowledge_base(
        None, principal, "kb-product", owner_scope=product, write=True
    )
    assert await helpers.selected_scope_allows_knowledge_base(
        None, principal, "kb-account", owner_scope=account, write=True
    )
    assert not await helpers.selected_scope_allows_knowledge_base(
        None,
        principal,
        "kb-sibling",
        owner_scope=ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-2"),
    )
    assert not await helpers.selected_scope_allows_knowledge_base(None, principal, "kb-ownerless", owner_scope=None)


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

    selected, scoped_principal = await helpers.selected_knowledge_base_operation_scope(_unscoped_request(), principal)

    assert selected == (account,)
    assert scoped_principal is principal


@pytest.mark.asyncio
async def test_selected_kb_creation_scope_binds_matching_budget_context(monkeypatch: pytest.MonkeyPatch) -> None:
    product = ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-1")
    hq = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1")
    scope_path = SimpleNamespace(segments=(SimpleNamespace(ref=product), SimpleNamespace(ref=hq)))
    monkeypatch.setattr(
        helpers,
        "resolve_admin_scope_selection",
        AsyncMock(return_value=("fabrikam", scope_path)),
    )
    budget_context = SimpleNamespace(policy_template_id="fabrikam-unscoped-tenant")
    resolve_budget = AsyncMock(return_value=budget_context)
    monkeypatch.setattr(helpers, "resolve_budget_context", resolve_budget)
    plugin_principal = object()
    monkeypatch.setattr(helpers, "to_plugin_auth_principal", lambda _principal: plugin_principal)
    monkeypatch.setattr(
        helpers,
        "principal_with_verified_scope",
        lambda principal, **_kwargs: principal.model_copy(update={"runtime_provider": "fabrikam"}),
    )

    class _Principal:
        tenant_name = "tenant-a"

        def __init__(self, values: dict[str, object] | None = None) -> None:
            self.values = values or {}

        def model_copy(self, *, update: dict[str, object]):
            return _Principal({**self.values, **update})

    principal = _Principal()
    selected, scoped_principal = await helpers.selected_knowledge_base_operation_scope(  # type: ignore[arg-type]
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
    monkeypatch.setattr(
        helpers,
        "selected_knowledge_base_scope_path",
        AsyncMock(return_value=selected_path),
    )

    class _EffectiveService:
        async def get_effective_config(self, **_kwargs):
            return SimpleNamespace(effective_resource_bindings=[])

    monkeypatch.setattr(helpers, "ScopedConfigEffectiveService", _EffectiveService)

    assert not await helpers.selected_scope_allows_knowledge_base(  # type: ignore[arg-type]
        _request(),
        SimpleNamespace(),
        "kb-loca",
        owner_scope=ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),
    )


@pytest.mark.asyncio
async def test_selected_scope_allows_inherited_owner_but_denies_unknown_legacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected_path = (ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-b"),)
    monkeypatch.setattr(
        helpers,
        "selected_knowledge_base_scope_path",
        AsyncMock(return_value=selected_path),
    )
    effective_bindings: list[SimpleNamespace] = []

    class _EffectiveService:
        async def get_effective_config(self, **_kwargs):
            return SimpleNamespace(effective_resource_bindings=effective_bindings)

    monkeypatch.setattr(helpers, "ScopedConfigEffectiveService", _EffectiveService)

    assert not await helpers.selected_scope_allows_knowledge_base(  # type: ignore[arg-type]
        _request(), SimpleNamespace(), "kb-legacy", owner_scope=None
    )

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
    helpers.selected_knowledge_base_scope_path.return_value = selected_path
    assert await helpers.selected_scope_allows_knowledge_base(  # type: ignore[arg-type]
        _request(), SimpleNamespace(), "kb-parent", owner_scope=parent_owner
    )
    assert not await helpers.selected_scope_allows_knowledge_base(
        _request(),
        SimpleNamespace(),
        "kb-parent",
        owner_scope=parent_owner,
        write=True,  # type: ignore[arg-type]
    )
    assert not await helpers.selected_scope_allows_knowledge_base(
        _request(),
        SimpleNamespace(),
        "kb-legacy",
        owner_scope=None,
        write=True,  # type: ignore[arg-type]
    )

    local_owner = selected_path[-1]
    assert await helpers.selected_scope_allows_knowledge_base(
        _request(),
        SimpleNamespace(),  # type: ignore[arg-type]
        "kb-locally-disabled",
        owner_scope=local_owner,
        write=True,
    )


@pytest.mark.asyncio
async def test_omitted_scope_addresses_only_ownerless_legacy_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        helpers,
        "knowledge_base_owner_scope_path",
        AsyncMock(return_value=None),
    )
    principal = SimpleNamespace(token_use=None)

    assert await helpers.selected_scope_allows_knowledge_base(
        _unscoped_request(),
        principal,  # type: ignore[arg-type]
        "kb-legacy",
        owner_scope=None,
    )
    assert not await helpers.selected_scope_allows_knowledge_base(
        _unscoped_request(),
        principal,  # type: ignore[arg-type]
        "kb-scoped",
        owner_scope=ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-1"),
    )


@pytest.mark.asyncio
async def test_prepared_scope_access_reuses_one_effective_config_for_fanout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1")
    monkeypatch.setattr(
        helpers,
        "selected_knowledge_base_scope_path",
        AsyncMock(return_value=(owner,)),
    )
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

    monkeypatch.setattr(helpers, "ScopedConfigEffectiveService", _EffectiveService)
    request = _request()

    await helpers.prepare_knowledge_base_scope_access(request, SimpleNamespace())  # type: ignore[arg-type]
    assert await helpers.selected_scope_allows_knowledge_base(
        request,
        SimpleNamespace(),
        "kb-1",
        owner_scope=owner,  # type: ignore[arg-type]
    )
    assert await helpers.selected_scope_allows_knowledge_base(
        request,
        SimpleNamespace(),
        "kb-2",
        owner_scope=owner,  # type: ignore[arg-type]
    )
    assert calls == 1


@pytest.mark.asyncio
async def test_real_authorization_helper_returns_404_for_sibling_bound_kb(monkeypatch: pytest.MonkeyPatch) -> None:
    product = ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-1")
    hq = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1")
    scope_path = SimpleNamespace(segments=(SimpleNamespace(ref=product), SimpleNamespace(ref=hq)))
    monkeypatch.setattr(
        helpers,
        "resolve_admin_scope_selection",
        AsyncMock(return_value=("fabrikam", scope_path)),
    )
    monkeypatch.setattr(
        helpers,
        "get_kb_from_database",
        AsyncMock(
            return_value=SimpleNamespace(
                id="kb-sibling",
                name="Sibling",
                available=True,
                created_by_user_id=None,
                owner_scope=ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-2"),
            )
        ),
    )
    monkeypatch.setattr(helpers, "_is_tenant_admin", AsyncMock(return_value=True))
    monkeypatch.setattr(helpers, "runtime_resource_is_enabled", lambda *_args, **_kwargs: True)

    with pytest.raises(HTTPException) as exc_info:
        await helpers.get_authorized_kb_from_database(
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
        helpers,
        "get_kb_from_database",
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
    monkeypatch.setattr(helpers, "_is_tenant_admin", AsyncMock(return_value=True))
    monkeypatch.setattr(helpers, "runtime_resource_is_enabled", lambda *_args, **_kwargs: True)

    with pytest.raises(HTTPException) as exc_info:
        await helpers.get_authorized_kb_from_database(
            "kb-sibling",
            principal,
            request=None,
            require_available=True,
        )

    assert exc_info.value.status_code == 404

    helpers.get_kb_from_database.return_value.owner_scope = account
    assert (
        await helpers.get_authorized_kb_from_database(
            "kb-local",
            principal,
            request=None,
            require_available=True,
        )
    ).owner_scope == account
