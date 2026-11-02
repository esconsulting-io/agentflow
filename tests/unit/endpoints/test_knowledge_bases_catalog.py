from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock

from fastapi import HTTPException, Request
import pytest

from app.endpoints import knowledge_bases_catalog as catalog, shared as shared_endpoint
from app.endpoints.knowledge_bases.scope_context import KnowledgeBaseScopeContext
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority
from framework.knowledge_bases import KnowledgeBase
from framework.plugins.contracts import ScopeRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


@asynccontextmanager
async def _read_session():
    yield AsyncMock()


pytestmark = pytest.mark.unit


def _request() -> Request:
    return Request({"type": "http", "headers": []})


def _user(*, admin: bool = False) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|kb-user"),
        email="kb-user@example.com",
        tenant_name="test-tenant",
        token_scopes=["agentflow:admin"] if admin else [],
        raw_token=None,
    )


def _scoped_user(*, admin: bool = False) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|kb-user"),
        email="kb-user@example.com",
        tenant_name="test-tenant",
        token_scopes=["agentflow:admin"] if admin else [],
        raw_token=None,
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "account", "scopeId": "account-1"},),
        runtime_context={
            "effectiveConfigDetail": {
                "effectiveResourceBindings": [],
                "governedResourceTypes": ["knowledge_base"],
                "resourceDecisions": [],
            }
        },
    )


def _agent():
    return SimpleNamespace(_db_agent_id="agent-db-id")


@pytest.fixture(autouse=True)
def isolate_owner_projection_boundary(monkeypatch):
    # These route tests own signed-resource decisions and payloads; the owner
    # projection has separate API/PostgreSQL and scaling coverage.
    monkeypatch.setattr(
        catalog,
        "resolve_knowledge_base_scope_context",
        AsyncMock(return_value=KnowledgeBaseScopeContext(authority=None)),
    )
    monkeypatch.setattr(catalog, "knowledge_base_assignment_authorizer", AsyncMock(return_value=None))


@pytest.fixture
def count_database():
    session = AsyncMock()
    result = MagicMock()
    result.mappings.return_value.all.return_value = [
        {"id": "kb-1", "file_count": 0, "chunk_count": 0},
        {"id": "kb-owned", "file_count": 0, "chunk_count": 0},
    ]
    session.execute.return_value = result
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=session)
    return SimpleNamespace(async_session_factory=factory)


@pytest.mark.asyncio
async def test_agent_kb_listing_uses_resolved_agent_database_id(monkeypatch, count_database):
    captured: dict[str, object] = {}

    async def _get_agent_by_id(agent_id: str, *, session=None):
        assert agent_id == "MainAgent"
        return _agent()

    async def _get_database():
        return count_database

    async def _list_knowledge_bases(**kwargs):
        captured.update(kwargs)
        return [KnowledgeBase(id="kb-1", name="Knowledge", description="Assigned KB")]

    monkeypatch.setattr(catalog, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(catalog, "get_active_agent_catalog_entry", _get_agent_by_id)
    monkeypatch.setattr(catalog, "get_database", _get_database)
    monkeypatch.setattr(catalog, "list_knowledge_bases", _list_knowledge_bases)

    result = await catalog.get_agent_knowledge_bases(request=_request(), id="MainAgent", current_user=_user())

    assert captured["agent_id"] == "agent-db-id"
    assert captured["enforce_read_policy"] is True
    assert result == [
        {
            "id": "kb-1",
            "name": "Knowledge",
            "description": "Assigned KB",
            "available": True,
            "file_count": 0,
            "chunk_count": 0,
        }
    ]


@pytest.mark.asyncio
async def test_agent_kb_listing_hides_signed_scope_denials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog, "get_agent_by_id", AsyncMock(return_value=_agent()))
    monkeypatch.setattr(catalog, "get_active_agent_catalog_entry", AsyncMock(return_value=_agent()))
    monkeypatch.setattr(
        catalog, "get_database", AsyncMock(return_value=SimpleNamespace(async_session_factory=_read_session))
    )
    monkeypatch.setattr(
        catalog,
        "list_knowledge_bases",
        AsyncMock(return_value=[KnowledgeBase(id="kb-denied", name="Denied", description=None)]),
    )

    result = await catalog.get_agent_knowledge_bases(request=_request(), id="MainAgent", current_user=_scoped_user())

    assert result == []


@pytest.mark.asyncio
async def test_agent_kb_listing_keeps_owned_kb_in_selected_scope(
    monkeypatch: pytest.MonkeyPatch, count_database
) -> None:
    owner = ScopeRef(provider="external", scope_type="account", scope_id="account-1")
    monkeypatch.setattr(catalog, "get_agent_by_id", AsyncMock(return_value=_agent()))
    monkeypatch.setattr(catalog, "get_database", AsyncMock(return_value=count_database))
    monkeypatch.setattr(catalog, "get_active_agent_catalog_entry", AsyncMock(return_value=_agent()))
    monkeypatch.setattr(
        catalog,
        "list_knowledge_bases",
        AsyncMock(
            return_value=[
                KnowledgeBase(
                    id="kb-owned",
                    name="Owned",
                    description=None,
                    owner_scope=owner,
                )
            ]
        ),
    )
    context = KnowledgeBaseScopeContext(
        authority=KnowledgeBaseScopeAuthority((owner,)),
        effective_kb_ids=frozenset({"kb-owned"}),
        exact_projection=True,
    )
    monkeypatch.setattr(catalog, "resolve_knowledge_base_scope_context", AsyncMock(return_value=context))
    monkeypatch.setattr(catalog, "runtime_resource_is_enabled", lambda *_args, **_kwargs: True)

    result = await catalog.get_agent_knowledge_bases(request=_request(), id="MainAgent", current_user=_scoped_user())

    assert result == [
        {"id": "kb-owned", "name": "Owned", "description": None, "available": True, "file_count": 0, "chunk_count": 0}
    ]


@pytest.mark.asyncio
async def test_agent_kb_assignment_validates_before_assigning_and_provisions(monkeypatch):
    db = object()

    async def _get_agent_by_id(_agent_id: str):
        return _agent()

    async def _get_database():
        return db

    monkeypatch.setattr(catalog, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(catalog, "get_database", _get_database)
    monkeypatch.setattr(
        catalog,
        "get_authorized_kb_from_database",
        AsyncMock(return_value=KnowledgeBase(id="kb-1", name="Knowledge", description=None)),
    )
    transaction = AsyncMock()
    monkeypatch.setattr(shared_endpoint, "attach_agent_resource_with_required_tools_in_transaction", transaction)
    runtime_cache = AsyncMock()
    monkeypatch.setattr(shared_endpoint, "invalidate_agent_resource_runtime_cache", runtime_cache)
    monkeypatch.setattr(catalog, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    await catalog.attach_knowledge_base_to_agent(
        request=_request(), id="MainAgent", knowledge_base_id="kb-1", current_user=_user(admin=True)
    )

    transaction.assert_awaited_once_with(
        db,
        "agent-db-id",
        resource_type="knowledge_base",
        resource_id="kb-1",
    )
    runtime_cache.assert_awaited_once_with(
        "agent-db-id",
        tools=True,
        operation="knowledge base attachment",
    )


@pytest.mark.asyncio
async def test_agent_kb_assignment_rejects_globally_unavailable_kb(monkeypatch):
    db = object()

    async def _get_agent_by_id(_agent_id: str):
        return _agent()

    async def _get_database():
        return db

    monkeypatch.setattr(catalog, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(catalog, "get_database", _get_database)
    monkeypatch.setattr(
        catalog,
        "get_authorized_kb_from_database",
        AsyncMock(side_effect=HTTPException(status_code=404, detail="Knowledge base 'kb-1' not found")),
    )
    attach = AsyncMock()
    monkeypatch.setattr(catalog, "attach_agent_resource_with_required_tools", attach)

    with pytest.raises(HTTPException) as exc:
        await catalog.attach_knowledge_base_to_agent(
            request=_request(),
            id="MainAgent",
            knowledge_base_id="kb-1",
            current_user=_user(admin=True),
        )

    assert exc.value.status_code == 404
    attach.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_kb_attach_rejects_signed_scope_denial_without_mutation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog, "get_agent_by_id", AsyncMock(return_value=_agent()))
    monkeypatch.setattr(catalog, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        catalog,
        "get_authorized_kb_from_database",
        AsyncMock(return_value=KnowledgeBase(id="kb-denied", name="Denied", description=None)),
    )
    attach = AsyncMock(side_effect=AssertionError("must not attach outside signed KB scope"))
    monkeypatch.setattr(catalog, "attach_agent_resource_with_required_tools", attach)

    with pytest.raises(HTTPException) as exc_info:
        await catalog.attach_knowledge_base_to_agent(
            request=_request(),
            id="MainAgent",
            knowledge_base_id="kb-denied",
            current_user=_scoped_user(admin=True),
        )

    assert exc_info.value.status_code == 404
    attach.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_kb_detach_rejects_signed_scope_denial_without_mutation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog, "get_agent_by_id", AsyncMock(return_value=_agent()))
    monkeypatch.setattr(catalog, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        catalog,
        "get_authorized_kb_from_database",
        AsyncMock(return_value=KnowledgeBase(id="kb-denied", name="Denied", description=None)),
    )
    detach = AsyncMock(side_effect=AssertionError("must not detach outside signed KB scope"))
    monkeypatch.setattr(catalog, "detach_agent_resource", detach)

    with pytest.raises(HTTPException) as exc_info:
        await catalog.detach_knowledge_base_from_agent(
            request=_request(),
            id="MainAgent",
            knowledge_base_id="kb-denied",
            current_user=_scoped_user(admin=True),
        )

    assert exc_info.value.status_code == 404
    detach.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_kb_detach_allows_an_unavailable_assigned_kb(monkeypatch: pytest.MonkeyPatch) -> None:
    db = SimpleNamespace(unassign_knowledge_base=AsyncMock(return_value=True))
    authorize = AsyncMock(return_value=KnowledgeBase(id="kb-1", name="Unavailable", description=None, available=False))
    monkeypatch.setattr(catalog, "get_agent_by_id", AsyncMock(return_value=_agent()))
    monkeypatch.setattr(catalog, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(catalog, "get_authorized_kb_from_database", authorize)
    detach = AsyncMock()
    monkeypatch.setattr(catalog, "detach_agent_resource", detach)
    monkeypatch.setattr(catalog, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    await catalog.detach_knowledge_base_from_agent(
        request=_request(),
        id="MainAgent",
        knowledge_base_id="kb-1",
        current_user=_user(admin=True),
    )

    detach.assert_awaited_once()
    authorize.assert_awaited_once()
    assert authorize.await_args.kwargs == {"request": ANY, "write": True}
    await detach.await_args.kwargs["unassign"]()
    db.unassign_knowledge_base.assert_awaited_once_with("agent-db-id", "kb-1")


@pytest.mark.asyncio
async def test_agent_kb_assignment_409_leaves_assignment_unpersisted(monkeypatch):
    db = object()

    async def _get_agent_by_id(_agent_id: str):
        return _agent()

    async def _get_database():
        return db

    monkeypatch.setattr(catalog, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(catalog, "get_database", _get_database)
    monkeypatch.setattr(
        catalog,
        "get_authorized_kb_from_database",
        AsyncMock(return_value=KnowledgeBase(id="kb-1", name="Knowledge", description=None)),
    )
    monkeypatch.setattr(
        shared_endpoint,
        "attach_agent_resource_with_required_tools_in_transaction",
        AsyncMock(side_effect=ValueError("Required tools are missing or inactive: retrieval")),
    )
    monkeypatch.setattr(
        shared_endpoint,
        "invalidate_agent_resource_runtime_cache",
        AsyncMock(side_effect=AssertionError("nothing changed, nothing to invalidate")),
    )
    monkeypatch.setattr(
        catalog,
        "invalidate_tenant_prompt_block_cache",
        lambda _tenant: pytest.fail("nothing changed, prompt cache must stay untouched"),
    )

    with pytest.raises(HTTPException) as exc:
        await catalog.attach_knowledge_base_to_agent(
            request=_request(), id="MainAgent", knowledge_base_id="kb-1", current_user=_user(admin=True)
        )

    assert exc.value.status_code == 409
    assert "Required tools are missing or inactive" in exc.value.detail


@pytest.mark.asyncio
async def test_agent_kb_search_scope_uses_resolved_agent_database_id(monkeypatch):
    seen_agent_ids: list[str] = []

    class _Db:
        async def get_knowledge_bases(self, agent_id: str) -> list[str]:
            seen_agent_ids.append(agent_id)
            return ["kb-1"]

    class _Kb:
        id = "kb-1"
        source_type = "file"

        async def search(self, *, query: str, params):
            return []

    async def _get_agent_by_id(_agent_id: str):
        return _agent()

    async def _get_database():
        return _Db()

    async def _get_authorized_kb_from_database(
        _kb_id: str,
        _current_user: AuthenticatedPrincipal,
        *,
        request: Request,
        require_available: bool,
    ):
        assert request.scope["type"] == "http"
        assert require_available is True
        return _Kb()

    async def _resolve_history_for_rewrite(**_kwargs):
        return None

    monkeypatch.setattr(catalog, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(catalog, "get_database", _get_database)
    monkeypatch.setattr(catalog, "get_authorized_kb_from_database", _get_authorized_kb_from_database)
    monkeypatch.setattr(catalog, "resolve_history_for_rewrite", _resolve_history_for_rewrite)

    result = await catalog.search_agent_knowledge_base(
        http_request=_request(),
        request=catalog.KBSearchRequest(query="find renewal notes"),
        id="MainAgent",
        knowledge_base_id="kb-1",
        current_user=_user(),
    )

    assert seen_agent_ids == ["agent-db-id"]
    assert result["documents"] == []


@pytest.mark.asyncio
async def test_agent_kb_search_results_carry_citation_identity(monkeypatch):
    """Agent-scoped search must serialize the same citation identity as /knowledge-bases/{id}/search."""

    class _Db:
        async def get_knowledge_bases(self, _agent_id: str) -> list[str]:
            return ["kb-1"]

    class _Kb:
        id = "kb-1"
        source_type = "file"

        async def search(self, *, query: str, params):  # noqa: ARG002
            return [
                {
                    "id": "chunk-1",
                    "content": "Renewal terms",
                    "metadata": {"source_file": "renewals.txt", "chunk_index": 0, "document_id": "doc-1"},
                }
            ]

    async def _get_agent_by_id(_agent_id: str):
        return _agent()

    async def _get_database():
        return _Db()

    async def _get_authorized_kb_from_database(  # noqa: ARG001
        _kb_id, _current_user, *, request: Request, require_available
    ):
        return _Kb()

    async def _resolve_history_for_rewrite(**_kwargs):
        return None

    monkeypatch.setattr(catalog, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(catalog, "get_database", _get_database)
    monkeypatch.setattr(catalog, "get_authorized_kb_from_database", _get_authorized_kb_from_database)
    monkeypatch.setattr(catalog, "resolve_history_for_rewrite", _resolve_history_for_rewrite)

    result = await catalog.search_agent_knowledge_base(
        http_request=_request(),
        request=catalog.KBSearchRequest(query="find renewal notes", search_type="hybrid"),
        id="MainAgent",
        knowledge_base_id="kb-1",
        current_user=_user(),
    )

    chunk = result["documents"][0]
    assert chunk["citation_id"] == "kb-1:chunk-1:0"
    assert chunk["source"] == "kb://kb-1/doc-1"
    assert chunk["kb_id"] == "kb-1"
    assert chunk["score_kind"] == "rrf"


@pytest.mark.asyncio
async def test_detaching_a_resource_another_selection_includes_is_a_conflict(monkeypatch) -> None:
    from framework.services.agent_tool_requirements import RequiredResourceError

    invalidate = AsyncMock()
    monkeypatch.setattr(shared_endpoint, "invalidate_agent_resource_runtime_cache", invalidate)
    unassign = AsyncMock(side_effect=RequiredResourceError("Skill 'planning' is required by tool 'planning'"))

    with pytest.raises(HTTPException) as exc_info:
        await shared_endpoint.detach_agent_resource(
            "agent-1", operation="skill detach", unassign=unassign, not_assigned_detail="missing"
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "Skill 'planning' is required by tool 'planning'"
    invalidate.assert_not_awaited()
