import asyncio

from fastapi import HTTPException, Request
import pytest

from app.endpoints import knowledge_base_scope
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.knowledge_bases import KnowledgeBase
from framework.plugins.contracts import ScopeRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


def _user(user_id: str = canonical_test_user_id("auth0|reader")) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(user_id=user_id, email="reader@example.com", tenant_name="syncly")


class _FakeDb:
    async def get_knowledge_bases(self, agent_id: str) -> list[str]:
        assert agent_id == "agent-db-id"
        return ["private-kb"]


@pytest.mark.asyncio
async def test_agent_kb_scope_requires_caller_read_access(monkeypatch):
    async def deny_private_kb(
        _kb_id: str,
        _current_user: AuthenticatedPrincipal,
        *,
        request,
        require_available: bool,
    ):
        assert request is None
        assert require_available is True
        raise HTTPException(status_code=404, detail="Knowledge base not found")

    monkeypatch.setattr(knowledge_base_scope, "get_authorized_kb_from_database", deny_private_kb)

    with pytest.raises(HTTPException) as exc_info:
        await knowledge_base_scope.resolve_agent_knowledge_base_scope(
            db=_FakeDb(),
            agent_db_id="agent-db-id",
            agent_name="MainAgent",
            requested_kb_ids=["private-kb"],
            current_user=_user("auth0|not-owner"),
        )

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_agent_kb_scope_returns_assigned_readable_ids(monkeypatch):
    async def allow_public_kb(
        _kb_id: str,
        _current_user: AuthenticatedPrincipal,
        *,
        request,
        require_available: bool,
    ):
        assert request is None
        assert require_available is True
        return None

    monkeypatch.setattr(knowledge_base_scope, "get_authorized_kb_from_database", allow_public_kb)

    assert await knowledge_base_scope.resolve_agent_knowledge_base_scope(
        db=_FakeDb(),
        agent_db_id="agent-db-id",
        agent_name="MainAgent",
        requested_kb_ids=["private-kb"],
        current_user=_user(),
    ) == ["private-kb"]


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


@pytest.mark.asyncio
async def test_implicit_scoped_agent_kbs_filter_sibling_assignments(monkeypatch: pytest.MonkeyPatch) -> None:
    class AssignedDb:
        pass

    principal = _user().model_copy(
        update={
            "runtime_provider": "xplor",
            "runtime_scope_path": ({"provider": "xplor", "scopeType": "hq", "scopeId": "hq-1"},),
        }
    )

    async def list_assigned(**kwargs):
        assert kwargs["agent_id"] == "agent-db-id"
        return [
            KnowledgeBase(
                id="kb-hq-1",
                name="HQ 1",
                description=None,
                owner_scope=ScopeRef(provider="xplor", scope_type="hq", scope_id="hq-1"),
            ),
            KnowledgeBase(
                id="kb-hq-2",
                name="HQ 2",
                description=None,
                owner_scope=ScopeRef(provider="xplor", scope_type="hq", scope_id="hq-2"),
            ),
        ]

    async def allows(_request, _current_user, _kb_id, *, owner_scope, selected_scope_path):
        assert selected_scope_path == (ScopeRef(provider="xplor", scope_type="hq", scope_id="hq-1"),)
        return owner_scope in selected_scope_path

    async def prepare(request, _current_user):
        assert isinstance(request, Request)

    monkeypatch.setattr(knowledge_base_scope, "list_knowledge_bases", list_assigned)
    monkeypatch.setattr(knowledge_base_scope, "selected_scope_allows_knowledge_base", allows)
    monkeypatch.setattr(knowledge_base_scope, "prepare_knowledge_base_scope_access", prepare)

    assert await knowledge_base_scope.resolve_requested_agent_knowledge_base_scope(
        db=AssignedDb(),
        agent_db_id="agent-db-id",
        agent_name="MainAgent",
        requested_kb_ids=None,
        current_user=principal,
    ) == ["kb-hq-1"]

    assert (
        await knowledge_base_scope.resolve_requested_agent_knowledge_base_scope(
            agent_db_id="agent-db-id",
            agent_name="MainAgent",
            requested_kb_ids=None,
            current_user=_user(),
        )
        is None
    )


@pytest.mark.asyncio
async def test_agent_kb_scope_authorizes_requested_kbs_concurrently(monkeypatch):
    class MultiKbDb:
        async def get_knowledge_bases(self, agent_id: str) -> list[str]:
            assert agent_id == "agent-db-id"
            return ["kb-1", "kb-2", "kb-3"]

    started: list[str] = []
    all_started = asyncio.Event()

    async def allow_public_kb(
        kb_id: str,
        _current_user: AuthenticatedPrincipal,
        *,
        request,
        require_available: bool,
    ):
        assert request is None
        assert require_available is True
        started.append(kb_id)
        if len(started) == 3:
            all_started.set()
        await asyncio.wait_for(all_started.wait(), timeout=0.2)
        return None

    monkeypatch.setattr(knowledge_base_scope, "get_authorized_kb_from_database", allow_public_kb)

    result = await knowledge_base_scope.resolve_agent_knowledge_base_scope(
        db=MultiKbDb(),
        agent_db_id="agent-db-id",
        agent_name="MainAgent",
        requested_kb_ids=["kb-1", "kb-2", "kb-3"],
        current_user=_user(),
    )

    assert result == ["kb-1", "kb-2", "kb-3"]
    assert started == ["kb-1", "kb-2", "kb-3"]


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
async def test_opt_in_resolves_assigned_readable_catalog_without_a_kb_mention(monkeypatch):
    """Turning automatic search on must work for ordinary chats, while off adds no catalog read."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    catalog = AsyncMock(return_value=[SimpleNamespace(id="kb-public", name="Policies", owner_scope=None)])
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
    assert await knowledge_base_scope.resolve_requested_agent_knowledge_base_scope(
        **args,
        resolve_default_catalog=True,
    ) == ["kb-public"]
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
