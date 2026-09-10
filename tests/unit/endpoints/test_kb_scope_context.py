from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from starlette.requests import Request

from app.endpoints.knowledge_bases import helpers as helpers_module, scope_context as scope_context_module
from app.endpoints.knowledge_bases.helpers import (
    knowledge_base_assignment_authorizer,
    visible_knowledge_base_ids,
)
from app.endpoints.knowledge_bases.scope_context import (
    KnowledgeBaseScopeContext,
    resolve_knowledge_base_scope_context,
    scope_context_allows_knowledge_base,
)
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority
from framework.plugins.contracts import ScopeRef
from framework.services.scoped_resource_binding_service import ScopedResourceBindingService

pytestmark = pytest.mark.asyncio


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "state": {}})


def _path() -> tuple[ScopeRef, ...]:
    return (
        ScopeRef(provider="xplor", scope_type="product", scope_id="demo-bms"),
        ScopeRef(provider="xplor", scope_type="hq", scope_id="national"),
        ScopeRef(provider="xplor", scope_type="account", scope_id="downtown"),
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
    list_bindings = AsyncMock(return_value=[])
    monkeypatch.setattr(ScopedResourceBindingService, "list_bindings", list_bindings)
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
    assert list_bindings.await_count == 2


async def test_binding_narrows_owner_visibility(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ScopedResourceBindingService,
        "list_bindings",
        AsyncMock(return_value=[SimpleNamespace(binding_action="remove")]),
    )
    kb = SimpleNamespace(id="hq-kb", owner_scope=_path()[1])

    denied = KnowledgeBaseScopeContext(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()),
        effective_kb_ids=frozenset(),
    )
    allowed = KnowledgeBaseScopeContext(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()),
        effective_kb_ids=frozenset({"hq-kb"}),
    )

    assert not await scope_context_allows_knowledge_base(denied, kb, manage=False)
    assert await scope_context_allows_knowledge_base(allowed, kb, manage=False)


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
    effective = SimpleNamespace(
        effective_resource_bindings=[SimpleNamespace(resource_type="knowledge_base", resource_id="account-kb")]
    )
    get_effective_config = AsyncMock(return_value=effective)
    list_bindings = AsyncMock(return_value=[SimpleNamespace(resource_type="knowledge_base", resource_id="account-kb")])
    monkeypatch.setattr(scope_context_module, "selected_knowledge_base_scope_path", selected_path)
    monkeypatch.setattr(
        scope_context_module,
        "ScopedConfigEffectiveService",
        lambda: SimpleNamespace(get_effective_config=get_effective_config),
    )
    monkeypatch.setattr(ScopedResourceBindingService, "list_bindings", list_bindings)
    principal = SimpleNamespace(runtime_scope_path=())
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)
    request = _request()

    first = await resolve_knowledge_base_scope_context(request, principal)
    second = await resolve_knowledge_base_scope_context(request, principal)

    assert first is second
    assert first.effective_kb_ids == frozenset({"account-kb"})
    assert first.bound_kb_ids == frozenset({"account-kb"})
    selected_path.assert_awaited_once_with(request, principal)
    get_effective_config.assert_awaited_once_with(provider="xplor", path=_path())
    list_bindings.assert_awaited_once_with(provider="xplor", resource_type="knowledge_base")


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
    monkeypatch.setattr(
        helpers_module,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(async_session_factory=lambda: session)),
    )
    authorizer = knowledge_base_assignment_authorizer(_request(), SimpleNamespace())

    assert authorizer is not None
    assert await authorizer([local_id]) == {local_id}
    assert session.execute.await_count == 1
    assert await authorizer([local_id, sibling_id, inherited_id]) == {local_id}
    assert session.execute.await_count == 2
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
