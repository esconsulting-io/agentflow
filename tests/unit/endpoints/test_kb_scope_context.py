import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from fastapi import HTTPException
import pytest
from starlette.requests import Request

from app.api_errors import ApiError
from app.endpoints.knowledge_bases import authorization as authorization_module
from app.endpoints.knowledge_bases.authorization import (
    get_authorized_kb_from_database,
    knowledge_base_assignment_authorizer,
    resolve_knowledge_base_scope,
    visible_knowledge_base_ids,
)
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from framework.plugins.contracts import ScopeRef
from framework.services import knowledge_base_scope_service as scope_service_module
from framework.services.knowledge_base_scope_service import knowledge_base_scope_allows
from framework.services.scoped_resource_binding_service import ScopedResourceBinding, ScopedResourceBindingService
from tests.fixtures.principals import authenticated_principal_fixture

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
                (b"x-agentflow-scope-provider", b"fabrikam"),
                (b"x-agentflow-scope-type", b"account"),
                (b"x-agentflow-scope-id", b"downtown"),
            ],
            "state": {},
        }
    )


def _principal(**updates):
    return authenticated_principal_fixture(user_id="auth0|kb-scope-reader", tenant_name="tenant-a", **updates)


def _allows(projection: KnowledgeBaseScopeProjection | None, kb, *, manage: bool) -> bool:
    return knowledge_base_scope_allows(projection, kb_id=kb.id, owner_scope=kb.owner_scope, manage=manage)


def _path() -> tuple[ScopeRef, ...]:
    return (
        ScopeRef(provider="fabrikam", scope_type="product", scope_id="demo-bms"),
        ScopeRef(provider="fabrikam", scope_type="hq", scope_id="national"),
        ScopeRef(provider="fabrikam", scope_type="account", scope_id="downtown"),
    )


async def test_strict_mode_rejects_missing_scope_for_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_KB_SCOPE_ENFORCEMENT", "strict")

    with pytest.raises(ApiError) as exc_info:
        await resolve_knowledge_base_scope(_request(), _principal())

    assert exc_info.value.status_code == 403
    assert exc_info.value.body.message == "Knowledge-base scope selection is required."


async def test_strict_creation_mode_rejects_only_missing_creation_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_KB_SCOPE_ENFORCEMENT", "strict_creation")
    principal = _principal()

    assert await resolve_knowledge_base_scope(_request(), principal) is None

    with pytest.raises(ApiError) as exc_info:
        await authorization_module.selected_knowledge_base_operation_scope(_request(), principal)

    assert exc_info.value.status_code == 403
    assert exc_info.value.body.message == "Knowledge-base scope selection is required."


async def test_invalid_scope_enforcement_mode_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_KB_SCOPE_ENFORCEMENT", "strcit")

    with pytest.raises(ApiError) as exc_info:
        await resolve_knowledge_base_scope(_request(), _principal())

    assert exc_info.value.status_code == 503
    assert exc_info.value.body.code == "knowledge_base_scope_unavailable"
    assert "is invalid" in exc_info.value.body.message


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
    context = KnowledgeBaseScopeProjection(authority=KnowledgeBaseScopeAuthority(selected_path=_path()))

    inherited = SimpleNamespace(id="hq-kb", owner_scope=_path()[1])
    local = SimpleNamespace(id="account-kb", owner_scope=_path()[2])
    sibling = SimpleNamespace(
        id="sibling-kb",
        owner_scope=ScopeRef(provider="fabrikam", scope_type="account", scope_id="airport"),
    )
    descendant_from_hq = SimpleNamespace(
        id="descendant-kb",
        owner_scope=ScopeRef(provider="fabrikam", scope_type="account", scope_id="downtown"),
    )
    unrelated_hq = SimpleNamespace(
        id="unrelated-hq-kb",
        owner_scope=ScopeRef(provider="fabrikam", scope_type="hq", scope_id="franchise"),
    )
    unknown = SimpleNamespace(id="unknown-kb", owner_scope=None)

    assert _allows(context, inherited, manage=False)
    assert not _allows(context, inherited, manage=True)
    assert _allows(context, local, manage=True)
    assert not _allows(context, sibling, manage=False)
    hq_context = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()[:2]),
    )
    assert not _allows(hq_context, descendant_from_hq, manage=False)
    assert not _allows(context, unrelated_hq, manage=False)
    assert not _allows(context, unknown, manage=False)


async def test_path_binding_narrows_reads_but_not_owner_management() -> None:
    kb = SimpleNamespace(id="account-kb", owner_scope=_path()[2])

    denied = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()),
        effective_kb_ids=frozenset(),
        bound_kb_ids=frozenset({"account-kb"}),
    )
    allowed = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()),
        effective_kb_ids=frozenset({"account-kb"}),
        bound_kb_ids=frozenset({"account-kb"}),
    )

    assert not _allows(denied, kb, manage=False)
    assert _allows(denied, kb, manage=True)
    assert _allows(allowed, kb, manage=False)


async def test_binding_on_unrelated_branch_does_not_narrow_owner_or_sibling_path() -> None:
    product_kb = SimpleNamespace(id="product-kb", owner_scope=_path()[0])
    # The resolver includes only bindings on the selected canonical path. A
    # Downtown-only decision therefore does not appear in either context.
    product_context = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()[:1]),
        bound_kb_ids=frozenset(),
    )
    airport_context = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(*_path()[:2], ScopeRef(provider="fabrikam", scope_type="account", scope_id="airport"))
        ),
        bound_kb_ids=frozenset(),
    )

    assert _allows(product_context, product_kb, manage=True)
    assert _allows(airport_context, product_kb, manage=False)


async def test_exact_runtime_projection_denies_empty_without_binding_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    list_bindings = AsyncMock()
    monkeypatch.setattr(ScopedResourceBindingService, "list_bindings", list_bindings)
    kb = SimpleNamespace(id="account-kb", owner_scope=_path()[2])
    context = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()),
        effective_kb_ids=frozenset(),
        exact_projection=True,
        runtime=True,
    )

    assert not _allows(context, kb, manage=False)
    list_bindings.assert_not_awaited()


@pytest.mark.parametrize("consumers", [1, 10])
async def test_selected_scope_single_flights_canonical_binding_resolution(monkeypatch, consumers) -> None:
    owner_path = AsyncMock(return_value=_path())
    effective_calls = 0

    class _EffectiveService:
        async def get_effective_config(self, **_kwargs):
            nonlocal effective_calls
            effective_calls += 1
            await asyncio.sleep(0)
            return SimpleNamespace(
                effective_resource_bindings=[SimpleNamespace(resource_id="account-kb", resource_type="knowledge_base")]
            )

    monkeypatch.setattr(authorization_module, "knowledge_base_owner_scope_path", owner_path)
    monkeypatch.setattr(authorization_module, "ScopedConfigEffectiveService", _EffectiveService)
    request = _request()
    principal = _principal()
    scopes = await asyncio.gather(*(resolve_knowledge_base_scope(request, principal) for _ in range(consumers)))
    assert all(scope is scopes[0] for scope in scopes)
    assert scopes[0].effective_kb_ids == frozenset({"account-kb"})
    assert scopes[0].exact_projection is True
    owner_path.assert_awaited_once_with(request, principal)
    assert effective_calls == 1


async def test_bulk_assignment_authorizer_loads_once_and_returns_only_manageable_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_id = str(uuid.uuid4())
    sibling_id = str(uuid.uuid4())
    inherited_id = str(uuid.uuid4())
    local = SimpleNamespace(
        id=local_id,
        owner_provider="fabrikam",
        owner_scope_type="account",
        owner_scope_id="downtown",
    )
    sibling = SimpleNamespace(
        id=sibling_id,
        owner_provider="fabrikam",
        owner_scope_type="account",
        owner_scope_id="airport",
    )
    inherited = SimpleNamespace(
        id=inherited_id,
        owner_provider="fabrikam",
        owner_scope_type="hq",
        owner_scope_id="national",
    )
    context = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(selected_path=_path()),
        effective_kb_ids=frozenset({local_id, inherited_id}),
        bound_kb_ids=frozenset({local_id, sibling_id, inherited_id}),
    )
    session = _Session([local, sibling, inherited])
    monkeypatch.setattr(authorization_module, "resolve_knowledge_base_scope", AsyncMock(return_value=context))
    get_database = AsyncMock(return_value=SimpleNamespace(async_session_factory=lambda: session))
    monkeypatch.setattr(scope_service_module, "get_database", get_database)
    authorizer = await knowledge_base_assignment_authorizer(_request(), _principal())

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
        _principal(),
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
    context = None
    ownerless = SimpleNamespace(id="legacy", owner_scope=None)
    scoped = SimpleNamespace(id="scoped", owner_scope=_path()[-1])
    assert _allows(context, ownerless, manage=manage)
    assert not _allows(context, scoped, manage=manage)


@pytest.mark.parametrize("request_present", [False, True])
async def test_unscoped_assignment_projection_excludes_classified_owners(
    monkeypatch: pytest.MonkeyPatch,
    request_present: bool,
) -> None:
    legacy_id, scoped_id = str(uuid.uuid4()), str(uuid.uuid4())
    session = _Session(
        [
            SimpleNamespace(id=legacy_id, owner_provider=None, owner_scope_type=None, owner_scope_id=None),
            SimpleNamespace(
                id=scoped_id, owner_provider="fabrikam", owner_scope_type="account", owner_scope_id="airport"
            ),
        ]
    )
    monkeypatch.setattr(authorization_module, "resolve_knowledge_base_scope", AsyncMock(return_value=None))
    monkeypatch.setattr(
        scope_service_module,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(async_session_factory=lambda: session)),
    )
    request = _request() if request_present else None
    assert await visible_knowledge_base_ids(request, _principal(), [legacy_id, scoped_id]) == [legacy_id]
    assert session.execute.await_count == 1


@pytest.mark.parametrize("deletion", [False, True])
async def test_unauthorized_scope_selector_is_rejected_before_kb_lookup(
    monkeypatch: pytest.MonkeyPatch,
    deletion: bool,
) -> None:
    rejected_scope = AsyncMock(side_effect=HTTPException(status_code=403, detail="scope forbidden"))
    database_lookup = AsyncMock(side_effect=AssertionError("foreign selector must be rejected before KB lookup"))
    monkeypatch.setattr(authorization_module, "knowledge_base_owner_scope_path", rejected_scope)
    monkeypatch.setattr(authorization_module, "_is_tenant_admin", AsyncMock(return_value=False))
    monkeypatch.setattr(authorization_module, "load_knowledge_base_for_runtime", database_lookup)
    monkeypatch.setattr(authorization_module, "load_knowledge_base_without_initialization", database_lookup)

    with pytest.raises(HTTPException) as exc_info:
        await get_authorized_kb_from_database(
            "private-kb-name",
            _principal(),
            request=_request(),
            write=deletion,
            management=deletion,
        )

    assert exc_info.value.status_code == 403
    database_lookup.assert_not_awaited()


async def test_tenant_runtime_empty_kb_scope_survives_background_serialization(monkeypatch) -> None:
    monkeypatch.setenv("AGENTFLOW_KB_SCOPE_ENFORCEMENT", "compatible")
    monkeypatch.setattr(authorization_module, "knowledge_base_owner_scope_path", AsyncMock(return_value=None))
    principal = _principal(
        token_use=RUNTIME_SESSION_TOKEN_USE,
        runtime_context={
            "effectiveConfigDetail": {
                "effectiveResourceBindings": [],
                "governedResourceTypes": ["knowledge_base"],
                "resourceDecisions": [],
            }
        },
    )
    saved = await resolve_knowledge_base_scope(_request(), principal)
    assert saved is not None
    restored = KnowledgeBaseScopeProjection.from_payload(saved.to_payload())
    assert restored.authority.deny_all is True
    assert restored.effective_kb_ids == frozenset()
    assert not restored.allows(kb_id="legacy", owner_scope=None, manage=False)


@pytest.mark.parametrize("mode", ["compatible", "strict_creation", "strict"])
async def test_tenant_runtime_creation_obeys_owner_rollout_phase(monkeypatch, mode) -> None:
    monkeypatch.setenv("AGENTFLOW_KB_SCOPE_ENFORCEMENT", mode)
    principal = _principal(token_use=RUNTIME_SESSION_TOKEN_USE, runtime_scope_path=())
    if mode == "compatible":
        assert await authorization_module.selected_knowledge_base_operation_scope(_request(), principal) == (
            None,
            principal,
        )
    else:
        with pytest.raises(ApiError) as error:
            await authorization_module.selected_knowledge_base_operation_scope(_request(), principal)
        assert error.value.status_code == 403
        assert error.value.body.message == "Knowledge-base scope selection is required."
