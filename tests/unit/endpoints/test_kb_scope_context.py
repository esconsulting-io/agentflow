import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from fastapi import HTTPException
import pytest
from starlette.requests import Request

from app.endpoints.knowledge_bases import helpers as helpers_module, scope_context as scope_context_module
from app.endpoints.knowledge_bases.helpers import (
    get_authorized_kb_for_deletion,
    get_authorized_kb_from_database,
    knowledge_base_assignment_authorizer,
    visible_knowledge_base_ids,
)
from app.endpoints.knowledge_bases.scope_context import (
    KnowledgeBaseScopeContext,
    knowledge_base_creation_scope_path,
    resolve_knowledge_base_scope_context,
    scope_context_allows_knowledge_base,
    selected_knowledge_base_scope_path,
)
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority
from framework.plugins.contracts import ScopeRef
from framework.services.scoped_resource_binding_service import ScopedResourceBinding, ScopedResourceBindingService

pytestmark = pytest.mark.asyncio


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "state": {}})


def _selected_request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [
                (b"x-agentflow-scope-provider", b"xplor"),
                (b"x-agentflow-scope-type", b"account"),
                (b"x-agentflow-scope-id", b"downtown"),
            ],
            "state": {},
        }
    )


def _path() -> tuple[ScopeRef, ...]:
    return (
        ScopeRef(provider="xplor", scope_type="product", scope_id="demo-bms"),
        ScopeRef(provider="xplor", scope_type="hq", scope_id="national"),
        ScopeRef(provider="xplor", scope_type="account", scope_id="downtown"),
    )


def _selected_request_with_path(
    path: tuple[ScopeRef, ...] | None = None,
    *,
    encoded_path: bytes | None = None,
    selected: ScopeRef | None = None,
) -> Request:
    asserted_path = path or _path()
    selected_scope = selected or asserted_path[-1]
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [
                (b"x-agentflow-scope-provider", b"xplor"),
                (b"x-agentflow-scope-type", selected_scope.scope_type.encode()),
                (b"x-agentflow-scope-id", selected_scope.scope_id.encode()),
                (
                    b"x-agentflow-scope-path",
                    encoded_path
                    or json.dumps(
                        [
                            {
                                "provider": ref.provider,
                                "scopeType": ref.scope_type,
                                "scopeId": ref.scope_id,
                            }
                            for ref in asserted_path
                        ]
                    ).encode(),
                ),
            ],
            "state": {},
        }
    )


async def test_runtime_scope_path_is_creation_ownership_intent(monkeypatch: pytest.MonkeyPatch) -> None:
    principal = SimpleNamespace(
        runtime_scope_path=[
            {"provider": ref.provider, "scopeType": ref.scope_type, "scopeId": ref.scope_id} for ref in _path()
        ],
    )
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: True)

    assert await selected_knowledge_base_scope_path(_request(), principal) == _path()


async def test_selected_scope_uses_provider_authorization_for_non_admin_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = AsyncMock(return_value=_path())
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)
    monkeypatch.setattr(scope_context_module, "is_tenant_admin_principal", AsyncMock(return_value=False))
    monkeypatch.setattr(scope_context_module, "require_resolved_scope_leaf", resolve)
    principal = SimpleNamespace(user_id="ordinary-user", token_scopes=())

    assert await selected_knowledge_base_scope_path(_selected_request(), principal) == _path()
    resolve.assert_awaited_once_with(
        provider_id="xplor",
        scope_type="account",
        scope_id="downtown",
        current_principal=principal,
        asserted_path=None,
    )


async def test_selected_scope_forwards_browser_asserted_path_for_provider_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = AsyncMock(return_value=_path())
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)
    monkeypatch.setattr(scope_context_module, "is_tenant_admin_principal", AsyncMock(return_value=True))
    monkeypatch.setattr(scope_context_module, "require_resolved_scope_leaf", resolve)
    principal = SimpleNamespace(user_id="admin", token_scopes=("agentflow:admin",))

    assert await selected_knowledge_base_scope_path(_selected_request_with_path(), principal) == _path()
    resolve.assert_awaited_once_with(
        provider_id="xplor",
        scope_type="account",
        scope_id="downtown",
        current_principal=principal,
        asserted_path=list(_path()),
    )


async def test_selected_scope_rejects_asserted_path_with_a_different_leaf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = AsyncMock()
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)
    monkeypatch.setattr(scope_context_module, "is_tenant_admin_principal", AsyncMock(return_value=True))
    monkeypatch.setattr(scope_context_module, "require_resolved_scope_leaf", resolve)
    request = _selected_request_with_path(selected=ScopeRef(provider="xplor", scope_type="account", scope_id="airport"))

    with pytest.raises(HTTPException) as exc_info:
        await selected_knowledge_base_scope_path(request, SimpleNamespace())

    assert exc_info.value.status_code == 403
    resolve.assert_not_awaited()


@pytest.mark.parametrize(
    "encoded_path",
    [
        b"not-json",
        b"[]",
        b'[{"provider":"xplor","scopeType":"account","scopeId":42}]',
        b'[{"provider_id":"xplor","scopeType":"account","scopeId":"downtown"}]',
        b'[{"provider":"other","scopeType":"account","scopeId":"downtown"}]',
        b'["downtown"]',
        b"[" * 1100 + b"]" * 1100,
    ],
)
async def test_selected_scope_rejects_malformed_asserted_paths(
    monkeypatch: pytest.MonkeyPatch,
    encoded_path: bytes,
) -> None:
    request = _selected_request_with_path(encoded_path=encoded_path)
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)
    monkeypatch.setattr(scope_context_module, "is_tenant_admin_principal", AsyncMock(return_value=True))
    resolve = AsyncMock()
    monkeypatch.setattr(scope_context_module, "require_resolved_scope_leaf", resolve)

    with pytest.raises(HTTPException) as exc_info:
        await selected_knowledge_base_scope_path(request, SimpleNamespace())

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Selected scope path header is invalid."
    resolve.assert_not_awaited()


async def test_non_admin_asserted_path_uses_principal_aware_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = AsyncMock(return_value=_path())
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)
    monkeypatch.setattr(scope_context_module, "is_tenant_admin_principal", AsyncMock(return_value=False))
    monkeypatch.setattr(scope_context_module, "require_resolved_scope_leaf", resolve)
    principal = SimpleNamespace(user_id="ordinary-user", token_scopes=())

    assert await selected_knowledge_base_scope_path(_selected_request_with_path(), principal) == _path()
    resolve.assert_awaited_once_with(
        provider_id="xplor",
        scope_type="account",
        scope_id="downtown",
        current_principal=principal,
        asserted_path=None,
    )


async def test_non_admin_selected_scope_cannot_become_creation_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = AsyncMock(return_value=_path())
    require_admin = AsyncMock(side_effect=HTTPException(status_code=403, detail="admin required"))
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)
    monkeypatch.setattr(scope_context_module, "require_resolved_scope_leaf", resolve)
    monkeypatch.setattr(scope_context_module, "require_tenant_admin_principal", require_admin)
    principal = SimpleNamespace(principal_type="user", user_id="ordinary-user", token_scopes=())

    with pytest.raises(HTTPException) as exc_info:
        await knowledge_base_creation_scope_path(_selected_request(), principal)

    assert exc_info.value.status_code == 403
    require_admin.assert_awaited_once()
    resolve.assert_not_awaited()


async def test_admin_selected_scope_can_become_creation_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = AsyncMock(return_value=_path())
    require_admin = AsyncMock()
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)
    monkeypatch.setattr(scope_context_module, "require_resolved_scope_leaf", resolve)
    monkeypatch.setattr(scope_context_module, "require_tenant_admin_principal", require_admin)
    principal = SimpleNamespace(principal_type="user", user_id="admin", token_scopes=("agentflow:admin",))

    assert await knowledge_base_creation_scope_path(_selected_request_with_path(), principal) == _path()
    require_admin.assert_awaited_once_with(
        principal,
        detail="Tenant admin permission required to create a scoped knowledge base.",
    )
    resolve.assert_awaited_once_with(
        provider_id="xplor",
        scope_type="account",
        scope_id="downtown",
        current_principal=principal,
        asserted_path=list(_path()),
    )


async def test_runtime_scope_can_become_creation_owner_without_admin_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_admin = AsyncMock()
    principal = SimpleNamespace(
        runtime_scope_path=[
            {"provider": ref.provider, "scopeType": ref.scope_type, "scopeId": ref.scope_id} for ref in _path()
        ],
    )
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: True)
    monkeypatch.setattr(scope_context_module, "require_tenant_admin_principal", require_admin)

    assert await knowledge_base_creation_scope_path(_request(), principal) == _path()
    require_admin.assert_not_awaited()


async def test_strict_mode_rejects_missing_scope_for_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_KB_SCOPE_ENFORCEMENT", "strict")
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)

    with pytest.raises(HTTPException) as exc_info:
        await resolve_knowledge_base_scope_context(_request(), SimpleNamespace())

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Knowledge-base scope selection is required."


async def test_strict_creation_mode_rejects_only_missing_creation_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_KB_SCOPE_ENFORCEMENT", "strict_creation")
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)
    principal = SimpleNamespace()

    read_context = await resolve_knowledge_base_scope_context(_request(), principal)
    assert read_context.authority is None

    with pytest.raises(HTTPException) as exc_info:
        await knowledge_base_creation_scope_path(_request(), principal)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Knowledge-base scope selection is required."


async def test_invalid_scope_enforcement_mode_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_KB_SCOPE_ENFORCEMENT", "strcit")
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)

    with pytest.raises(HTTPException) as exc_info:
        await resolve_knowledge_base_scope_context(_request(), SimpleNamespace())

    assert exc_info.value.status_code == 503
    assert "is invalid" in exc_info.value.detail


def _binding(resource_id: str, scope: ScopeRef | None = None) -> ScopedResourceBinding:
    owner = scope or _path()[2]
    return ScopedResourceBinding(
        id=f"binding-{resource_id}",
        provider=owner.provider,
        scope_type=owner.scope_type,
        scope_id=owner.scope_id,
        resource_type="knowledge_base",
        resource_id=resource_id,
        binding_action="add",
        binding_document={},
        inheritance_policy="inherit",
        included_external_scope_ids=[],
        excluded_external_scope_ids=[],
        created_at=None,
        updated_at=None,
    )


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _Session:
    def __init__(self, rows):
        self._rows = rows
        self.execute = AsyncMock(return_value=_Rows(rows))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return None


async def test_owner_boundary_allows_inheritance_but_denies_sibling_ancestor_unrelated_and_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = KnowledgeBaseScopeContext(authority=KnowledgeBaseScopeAuthority(selected_path=_path()))

    inherited = SimpleNamespace(id="hq-kb", owner_scope=_path()[1])
    local = SimpleNamespace(id="account-kb", owner_scope=_path()[2])
    sibling = SimpleNamespace(
        id="sibling-kb",
        owner_scope=ScopeRef(provider="xplor", scope_type="account", scope_id="airport"),
    )
    descendant_from_hq = SimpleNamespace(
        id="descendant-kb",
        owner_scope=ScopeRef(provider="xplor", scope_type="account", scope_id="downtown"),
    )
    unrelated_hq = SimpleNamespace(
        id="unrelated-hq-kb",
        owner_scope=ScopeRef(provider="xplor", scope_type="hq", scope_id="franchise"),
    )
    unknown = SimpleNamespace(id="unknown-kb", owner_scope=None)

    assert await scope_context_allows_knowledge_base(context, inherited, manage=False)
    assert not await scope_context_allows_knowledge_base(context, inherited, manage=True)
    assert await scope_context_allows_knowledge_base(context, local, manage=True)
    assert not await scope_context_allows_knowledge_base(context, sibling, manage=False)
    hq_context = KnowledgeBaseScopeContext(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()[:2]),
    )
    assert not await scope_context_allows_knowledge_base(hq_context, descendant_from_hq, manage=False)
    assert not await scope_context_allows_knowledge_base(context, unrelated_hq, manage=False)
    assert not await scope_context_allows_knowledge_base(context, unknown, manage=False)


async def test_path_binding_narrows_reads_but_not_owner_management() -> None:
    kb = SimpleNamespace(id="account-kb", owner_scope=_path()[2])

    denied = KnowledgeBaseScopeContext(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()),
        effective_kb_ids=frozenset(),
        bound_kb_ids=frozenset({"account-kb"}),
    )
    allowed = KnowledgeBaseScopeContext(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()),
        effective_kb_ids=frozenset({"account-kb"}),
        bound_kb_ids=frozenset({"account-kb"}),
    )

    assert not await scope_context_allows_knowledge_base(denied, kb, manage=False)
    assert await scope_context_allows_knowledge_base(denied, kb, manage=True)
    assert await scope_context_allows_knowledge_base(allowed, kb, manage=False)


async def test_binding_on_unrelated_branch_does_not_narrow_owner_or_sibling_path() -> None:
    product_kb = SimpleNamespace(id="product-kb", owner_scope=_path()[0])
    # The resolver includes only bindings on the selected canonical path. A
    # Downtown-only decision therefore does not appear in either context.
    product_context = KnowledgeBaseScopeContext(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()[:1]),
        effective_kb_ids=frozenset(),
        bound_kb_ids=frozenset(),
    )
    airport_context = KnowledgeBaseScopeContext(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(*_path()[:2], ScopeRef(provider="xplor", scope_type="account", scope_id="airport"))
        ),
        effective_kb_ids=frozenset(),
        bound_kb_ids=frozenset(),
    )

    assert await scope_context_allows_knowledge_base(product_context, product_kb, manage=True)
    assert await scope_context_allows_knowledge_base(airport_context, product_kb, manage=False)


async def test_exact_runtime_projection_denies_empty_without_binding_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    list_bindings = AsyncMock()
    monkeypatch.setattr(ScopedResourceBindingService, "list_bindings", list_bindings)
    kb = SimpleNamespace(id="account-kb", owner_scope=_path()[2])
    context = KnowledgeBaseScopeContext(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()),
        effective_kb_ids=frozenset(),
        exact_projection=True,
        runtime=True,
    )

    assert not await scope_context_allows_knowledge_base(context, kb, manage=False)
    list_bindings.assert_not_awaited()


async def test_selected_scope_context_is_resolved_once_per_request(monkeypatch: pytest.MonkeyPatch) -> None:
    selected_path = AsyncMock(return_value=_path())
    list_bindings_for_path = AsyncMock(return_value=[_binding("account-kb")])
    monkeypatch.setattr(scope_context_module, "selected_knowledge_base_scope_path", selected_path)
    monkeypatch.setattr(ScopedResourceBindingService, "list_bindings_for_path", list_bindings_for_path)
    principal = SimpleNamespace(runtime_scope_path=())
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)
    request = _request()

    first = await resolve_knowledge_base_scope_context(request, principal)
    second = await resolve_knowledge_base_scope_context(request, principal)

    assert first is second
    assert first.effective_kb_ids == frozenset({"account-kb"})
    assert first.bound_kb_ids == frozenset({"account-kb"})
    selected_path.assert_awaited_once_with(request, principal)
    list_bindings_for_path.assert_awaited_once_with(
        provider="xplor",
        path=_path(),
        resource_type="knowledge_base",
    )


async def test_selected_scope_context_single_flights_concurrent_loaders(monkeypatch: pytest.MonkeyPatch) -> None:
    selected_path = AsyncMock(return_value=_path())
    list_bindings_for_path = AsyncMock(return_value=[])
    monkeypatch.setattr(scope_context_module, "selected_knowledge_base_scope_path", selected_path)
    monkeypatch.setattr(ScopedResourceBindingService, "list_bindings_for_path", list_bindings_for_path)
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)
    request = _request()
    principal = SimpleNamespace(runtime_scope_path=())

    contexts = await asyncio.gather(*(resolve_knowledge_base_scope_context(request, principal) for _ in range(10)))

    assert all(context is contexts[0] for context in contexts)
    selected_path.assert_awaited_once()
    list_bindings_for_path.assert_awaited_once()


async def test_bulk_assignment_authorizer_loads_once_and_returns_only_manageable_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_id = str(uuid.uuid4())
    sibling_id = str(uuid.uuid4())
    inherited_id = str(uuid.uuid4())
    local = SimpleNamespace(
        id=local_id,
        owner_provider="xplor",
        owner_scope_type="account",
        owner_scope_id="downtown",
    )
    sibling = SimpleNamespace(
        id=sibling_id,
        owner_provider="xplor",
        owner_scope_type="account",
        owner_scope_id="airport",
    )
    inherited = SimpleNamespace(
        id=inherited_id,
        owner_provider="xplor",
        owner_scope_type="hq",
        owner_scope_id="national",
    )
    context = KnowledgeBaseScopeContext(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()),
        effective_kb_ids=frozenset({local_id, inherited_id}),
        bound_kb_ids=frozenset({local_id, sibling_id, inherited_id}),
    )
    session = _Session([local, sibling, inherited])
    monkeypatch.setattr(
        helpers_module,
        "resolve_knowledge_base_scope_context",
        AsyncMock(return_value=context),
    )
    get_database = AsyncMock(return_value=SimpleNamespace(async_session_factory=lambda: session))
    monkeypatch.setattr(helpers_module, "get_database", get_database)
    authorizer = await knowledge_base_assignment_authorizer(_request(), SimpleNamespace())

    assert authorizer is not None
    session.execute.return_value = _Rows([local])
    one = await authorizer([local_id], session)
    assert one.readable_ids == frozenset({local_id})
    assert one.manageable_ids == frozenset({local_id})
    assert session.execute.await_count == 1
    session.execute.return_value = _Rows([local, sibling, inherited])
    many = await authorizer([local_id, sibling_id, inherited_id], session)
    assert many.readable_ids == frozenset({local_id, inherited_id})
    assert many.manageable_ids == frozenset({local_id})
    assert session.execute.await_count == 2
    # A validator-owned transaction supplies its active session, so assignment
    # authorization never checks out a second pooled connection while locked.
    get_database.assert_not_awaited()
    assert await visible_knowledge_base_ids(
        _request(),
        SimpleNamespace(),
        [local_id, sibling_id, inherited_id],
    ) == [local_id, inherited_id]
    # One row and many rows both cost exactly one SQL round trip per projection.
    assert session.execute.await_count == 3
    statement = str(session.execute.await_args.args[0])
    assert "knowledge_bases.owner_provider" in statement
    assert "knowledge_bases.owner_scope_type" in statement
    assert "knowledge_bases.owner_scope_id" in statement
    assert "knowledge_bases.config" not in statement
    assert "knowledge_bases.metadata" not in statement


@pytest.mark.parametrize("manage", [False, True])
async def test_omitted_scope_only_allows_ownerless_legacy_knowledge_bases(manage: bool) -> None:
    context = KnowledgeBaseScopeContext(authority=None)
    ownerless = SimpleNamespace(id="legacy", owner_scope=None)
    scoped = SimpleNamespace(id="scoped", owner_scope=_path()[-1])
    assert await scope_context_allows_knowledge_base(context, ownerless, manage=manage)
    assert not await scope_context_allows_knowledge_base(context, scoped, manage=manage)


async def test_unscoped_assignment_projection_excludes_classified_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_id, scoped_id = str(uuid.uuid4()), str(uuid.uuid4())
    session = _Session(
        [
            SimpleNamespace(id=legacy_id, owner_provider=None, owner_scope_type=None, owner_scope_id=None),
            SimpleNamespace(id=scoped_id, owner_provider="xplor", owner_scope_type="account", owner_scope_id="airport"),
        ]
    )
    monkeypatch.setattr(
        helpers_module,
        "resolve_knowledge_base_scope_context",
        AsyncMock(return_value=KnowledgeBaseScopeContext(authority=None)),
    )
    monkeypatch.setattr(
        helpers_module, "get_database", AsyncMock(return_value=SimpleNamespace(async_session_factory=lambda: session))
    )
    assert await visible_knowledge_base_ids(_request(), SimpleNamespace(), [legacy_id, scoped_id]) == [legacy_id]
    assert session.execute.await_count == 1


@pytest.mark.parametrize("deletion", [False, True])
async def test_unauthorized_scope_selector_is_rejected_before_kb_lookup(
    monkeypatch: pytest.MonkeyPatch,
    deletion: bool,
) -> None:
    rejected_scope = AsyncMock(side_effect=HTTPException(status_code=403, detail="scope forbidden"))
    database_lookup = AsyncMock(side_effect=AssertionError("foreign selector must be rejected before KB lookup"))
    monkeypatch.setattr(helpers_module, "resolve_knowledge_base_scope_context", rejected_scope)
    monkeypatch.setattr(helpers_module, "_is_tenant_admin", AsyncMock(return_value=False))
    monkeypatch.setattr(helpers_module, "get_kb_from_database", database_lookup)
    monkeypatch.setattr(helpers_module, "load_knowledge_base_without_initialization", database_lookup)

    with pytest.raises(HTTPException) as exc_info:
        if deletion:
            await get_authorized_kb_for_deletion(
                "private-kb-name",
                SimpleNamespace(),
                request=_request(),
            )
        else:
            await get_authorized_kb_from_database(
                "private-kb-name",
                SimpleNamespace(),
                request=_request(),
            )

    assert exc_info.value.status_code == 403
    database_lookup.assert_not_awaited()
