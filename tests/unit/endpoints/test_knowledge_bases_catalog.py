from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
import pytest

from app.endpoints import knowledge_bases_catalog as catalog, shared as shared_endpoint
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.knowledge_bases import KnowledgeBase
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _stub_core_permission_lookup():
    """Resolve non-admin principals deterministically.

    The non-admin ``_user()`` reaches ``require_tenant_admin_principal``, which
    resolves ``permissionType`` through the Syncly Core API. Stubbing the lookup
    to ``default`` keeps these tests hermetic and order-independent instead of
    relying on an unset ``GRAPHQL_DEFAULT_URL`` plus a clean cross-test cache.
    The dev-bypass admin ``_user(admin=True)`` short-circuits before the lookup.
    """
    with patch(
        "app.endpoints.principal_guards.get_user_permission_type",
        new=AsyncMock(return_value="default"),
    ):
        yield


def _user(*, admin: bool = False) -> AuthenticatedPrincipal:
    """Admin path uses the dev-bypass user ID so the guard skips the Core API."""
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user") if admin else canonical_test_user_id("auth0|kb-user"),
        email="kb-user@example.com",
        tenant_name="test-tenant",
        token_scopes=[],
        raw_token=None,
    )


def _agent():
    return SimpleNamespace(_db_agent_id="agent-db-id")


@pytest.mark.asyncio
async def test_agent_kb_listing_uses_resolved_agent_database_id(monkeypatch):
    captured: dict[str, object] = {}

    async def _get_agent_by_id(agent_id: str):
        assert agent_id == "MainAgent"
        return _agent()

    async def _get_database():
        return object()

    async def _list_knowledge_bases(**kwargs):
        captured.update(kwargs)
        return [KnowledgeBase(id="kb-1", name="Knowledge", description="Assigned KB")]

    monkeypatch.setattr(catalog, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(catalog, "get_database", _get_database)
    monkeypatch.setattr(catalog, "list_knowledge_bases", _list_knowledge_bases)

    result = await catalog.get_agent_knowledge_bases(id="MainAgent", current_user=_user())

    assert captured["agent_id"] == "agent-db-id"
    assert captured["enforce_read_policy"] is True
    assert result == [{"id": "kb-1", "name": "Knowledge", "description": "Assigned KB"}]


@pytest.mark.asyncio
async def test_agent_kb_assignment_validates_before_assigning_and_provisions(monkeypatch):
    db = object()

    async def _get_agent_by_id(_agent_id: str):
        return _agent()

    async def _get_database():
        return db

    async def _get_knowledge_base(_db, _knowledge_base_id: str):
        return KnowledgeBase(id="kb-1", name="Knowledge", description=None)

    monkeypatch.setattr(catalog, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(catalog, "get_database", _get_database)
    monkeypatch.setattr(catalog, "get_knowledge_base", _get_knowledge_base)
    transaction = AsyncMock()
    monkeypatch.setattr(shared_endpoint, "attach_agent_resource_with_required_tools_in_transaction", transaction)
    runtime_cache = AsyncMock()
    monkeypatch.setattr(shared_endpoint, "invalidate_agent_resource_runtime_cache", runtime_cache)
    monkeypatch.setattr(catalog, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    await catalog.attach_knowledge_base_to_agent(
        id="MainAgent", knowledge_base_id="kb-1", current_user=_user(admin=True)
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

    async def _get_knowledge_base(_db, _knowledge_base_id: str):
        return None

    monkeypatch.setattr(catalog, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(catalog, "get_database", _get_database)
    monkeypatch.setattr(catalog, "get_knowledge_base", _get_knowledge_base)
    attach = AsyncMock()
    monkeypatch.setattr(catalog, "attach_agent_resource_with_required_tools", attach)

    with pytest.raises(HTTPException) as exc:
        await catalog.attach_knowledge_base_to_agent(
            id="MainAgent",
            knowledge_base_id="kb-1",
            current_user=_user(admin=True),
        )

    assert exc.value.status_code == 404
    attach.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_kb_assignment_409_leaves_assignment_unpersisted(monkeypatch):
    db = object()

    async def _get_agent_by_id(_agent_id: str):
        return _agent()

    async def _get_database():
        return db

    async def _get_knowledge_base(_db, _knowledge_base_id: str):
        return KnowledgeBase(id="kb-1", name="Knowledge", description=None)

    monkeypatch.setattr(catalog, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(catalog, "get_database", _get_database)
    monkeypatch.setattr(catalog, "get_knowledge_base", _get_knowledge_base)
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
            id="MainAgent", knowledge_base_id="kb-1", current_user=_user(admin=True)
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
        require_available: bool,
    ):
        assert require_available is True
        return _Kb()

    async def _resolve_history_for_rewrite(**_kwargs):
        return None

    monkeypatch.setattr(catalog, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(catalog, "get_database", _get_database)
    monkeypatch.setattr(catalog, "get_authorized_kb_from_database", _get_authorized_kb_from_database)
    monkeypatch.setattr(catalog, "resolve_history_for_rewrite", _resolve_history_for_rewrite)

    result = await catalog.search_agent_knowledge_base(
        request=catalog.KBSearchRequest(query="find renewal notes"),
        id="MainAgent",
        knowledge_base_id="kb-1",
        current_user=_user(),
    )

    assert seen_agent_ids == ["agent-db-id"]
    assert result["documents"] == []
