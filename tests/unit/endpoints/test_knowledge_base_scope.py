from unittest.mock import AsyncMock

from fastapi import HTTPException, Request
import pytest

from app.endpoints import knowledge_base_scope
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.plugins.contracts import ScopeRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _owner_projection(monkeypatch):
    # These tests own assignment/content authorization; the batched owner
    # projection is covered at its helper and PostgreSQL boundaries.
    async def readable_assigned_ids(_request, _principal, ids):
        return ids

    monkeypatch.setattr(knowledge_base_scope, "visible_knowledge_base_ids", readable_assigned_ids)


def _user(user_id: str = canonical_test_user_id("auth0|reader")) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(user_id=user_id, email="reader@example.com", tenant_name="contoso")


class _FakeDb:
    async def get_knowledge_bases(self, agent_id: str) -> list[str]:
        assert agent_id == "agent-db-id"
        return ["private-kb"]


@pytest.mark.asyncio
async def test_agent_kb_scope_empty_list_is_authoritative():
    assert (
        await knowledge_base_scope.resolve_agent_knowledge_base_scope(
            db=_FakeDb(),
            agent_db_id="agent-db-id",
            agent_name="MainAgent",
            requested_kb_ids=[],
            current_user=_user(),
        )
        == []
    )


@pytest.mark.asyncio
async def test_requested_agent_kb_scope_none_does_not_touch_database(monkeypatch):
    monkeypatch.setattr(
        knowledge_base_scope,
        "get_database",
        pytest.fail,
    )
    assert (
        await knowledge_base_scope.resolve_requested_agent_knowledge_base_scope(
            db=None,
            agent_db_id="agent-db-id",
            agent_name="MainAgent",
            requested_kb_ids=None,
            current_user=_user(),
        )
        is None
    )


@pytest.mark.asyncio
async def test_implicit_scope_does_not_copy_root_assignments_to_delegated_agents(monkeypatch) -> None:
    from framework.context.tool_context import clear_context, get_knowledge_base_scope
    from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection

    owner = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1")
    context = KnowledgeBaseScopeProjection(authority=KnowledgeBaseScopeAuthority(selected_path=(owner,)))
    monkeypatch.setattr(knowledge_base_scope, "resolve_knowledge_base_scope", AsyncMock(return_value=context))
    request = Request({"type": "http", "headers": []})
    try:
        result = await knowledge_base_scope.resolve_requested_agent_knowledge_base_scope(
            db=object(),
            agent_db_id="root",
            agent_name="MainAgent",
            requested_kb_ids=None,
            current_user=_user(),
            http_request=request,
        )
        assert result is None
        assert get_knowledge_base_scope().authority.selected_path == (owner,)
    finally:
        clear_context()


@pytest.mark.asyncio
async def test_agent_kb_scope_rejects_duplicate_ids_before_database_access():
    class MultiKbDb:
        async def get_knowledge_bases(self, agent_id: str) -> list[str]:
            pytest.fail(f"database accessed for duplicate KB scope on {agent_id}")

    with pytest.raises(HTTPException) as exc_info:
        await knowledge_base_scope.resolve_agent_knowledge_base_scope(
            db=MultiKbDb(),
            agent_db_id="agent-db-id",
            agent_name="MainAgent",
            requested_kb_ids=["kb-1", "kb-1", "kb-2"],
            current_user=_user(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "knowledge_bases cannot contain duplicate values"


@pytest.mark.asyncio
@pytest.mark.parametrize("kb_count", [1, 10])
async def test_opt_in_resolves_assigned_readable_catalog_without_a_kb_mention(monkeypatch, kb_count):
    """Turning automatic search on must work for ordinary chats, while off adds no catalog read."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    ids = [f"{index + 1:08x}-0000-4000-8000-000000000000" for index in range(kb_count)]
    catalog = AsyncMock(return_value=[SimpleNamespace(id=kb_id, name="Policies", owner_scope=None) for kb_id in ids])
    monkeypatch.setattr(knowledge_base_scope, "list_knowledge_bases", catalog)
    principal = _user()
    db = object()
    args = {
        "db": db,
        "agent_db_id": "agent-db-id",
        "agent_name": "DocsAgent",
        "requested_kb_ids": None,
        "current_user": principal,
    }
    assert await knowledge_base_scope.resolve_requested_agent_knowledge_base_scope(**args) is None
    catalog.assert_not_awaited()
    assert (
        await knowledge_base_scope.resolve_requested_agent_knowledge_base_scope(
            **args,
            resolve_default_catalog=True,
        )
        == ids
    )
    catalog.assert_awaited_once_with(
        db=db,
        agent_id="agent-db-id",
        user_id=principal.user_id,
        include_private=False,
        enforce_read_policy=True,
    )
    assert (
        await knowledge_base_scope.resolve_requested_agent_knowledge_base_scope(
            **{**args, "requested_kb_ids": []},
            resolve_default_catalog=True,
        )
        == []
    )
    assert catalog.await_count == 1
