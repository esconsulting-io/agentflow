import asyncio
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest
from starlette.requests import Request

from app.endpoints import knowledge_base_scope
from app.endpoints.knowledge_bases import scope_context as scope_context_module
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.context.tool_context import clear_context, get_knowledge_base_scope
from framework.plugins.contracts import ScopeRef
from framework.services.scoped_resource_binding_service import ScopedResourceBindingService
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
    http_request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {}})

    async def deny_private_kb(
        _kb_id: str,
        _current_user: AuthenticatedPrincipal,
        *,
        require_available: bool,
        request: Request,
    ):
        assert require_available is True
        assert request is http_request
        raise HTTPException(status_code=404, detail="Knowledge base not found")

    monkeypatch.setattr(knowledge_base_scope, "visible_knowledge_base_ids", AsyncMock(return_value=["private-kb"]))
    monkeypatch.setattr(knowledge_base_scope, "get_authorized_kb_from_database", deny_private_kb)

    with pytest.raises(HTTPException) as exc_info:
        await knowledge_base_scope.resolve_agent_knowledge_base_scope(
            db=_FakeDb(),
            agent_db_id="agent-db-id",
            agent_name="MainAgent",
            requested_kb_ids=["private-kb"],
            current_user=_user("auth0|not-owner"),
            http_request=http_request,
        )

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_agent_kb_scope_does_not_disclose_foreign_retained_assignment(monkeypatch):
    http_request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {}})

    async def hide_foreign_assignment(
        request: Request | None,
        _current_user: AuthenticatedPrincipal,
        kb_ids: list[str],
    ) -> list[str]:
        assert request is http_request
        assert kb_ids == ["private-kb"]
        return []

    monkeypatch.setattr(knowledge_base_scope, "visible_knowledge_base_ids", hide_foreign_assignment)
    monkeypatch.setattr(knowledge_base_scope, "get_authorized_kb_from_database", pytest.fail)

    errors: list[HTTPException] = []
    for requested_kb_id in ("private-kb", "unassigned-kb"):
        with pytest.raises(HTTPException) as exc_info:
            await knowledge_base_scope.resolve_agent_knowledge_base_scope(
                db=_FakeDb(),
                agent_db_id="agent-db-id",
                agent_name="MainAgent",
                requested_kb_ids=[requested_kb_id],
                current_user=_user("auth0|not-owner"),
                http_request=http_request,
            )
        errors.append(exc_info.value)

    assert [(error.status_code, error.detail.split(" Denied knowledge base IDs:")[0]) for error in errors] == [
        (403, "No requested knowledge bases are assigned to this agent."),
        (403, "No requested knowledge bases are assigned to this agent."),
    ]


@pytest.mark.asyncio
async def test_agent_kb_scope_returns_assigned_readable_ids(monkeypatch):
    async def allow_public_kb(
        _kb_id: str,
        _current_user: AuthenticatedPrincipal,
        *,
        require_available: bool,
    ):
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
async def test_requested_agent_kb_scope_none_carries_authority_separately_from_agent_assignments():
    http_request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {}})
    current_user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|scoped-reader"),
        tenant_name="syncly",
        runtime_provider="xplor",
        runtime_scope_path=({"provider": "xplor", "scopeType": "account", "scopeId": "account-downtown"},),
        runtime_effective_config={},
    )
    try:
        result = await knowledge_base_scope.resolve_requested_agent_knowledge_base_scope(
            db=_FakeDb(),
            agent_db_id="agent-db-id",
            agent_name="MainAgent",
            requested_kb_ids=None,
            current_user=current_user,
            http_request=http_request,
        )
        projection = get_knowledge_base_scope()
    finally:
        clear_context()

    assert result is None
    assert projection is not None
    assert projection.authority.selected_scope is not None
    assert projection.authority.selected_scope.scope_id == "account-downtown"


@pytest.mark.asyncio
async def test_non_admin_selected_headers_bind_execution_authority(monkeypatch: pytest.MonkeyPatch):
    headers = [
        (b"x-agentflow-scope-provider", b"xplor"),
        (b"x-agentflow-scope-type", b"account"),
        (b"x-agentflow-scope-id", b"account-downtown"),
    ]
    http_request = Request({"type": "http", "method": "POST", "path": "/", "headers": headers, "state": {}})
    selected_path = (
        ScopeRef(provider="xplor", scope_type="product", scope_id="demo-bms"),
        ScopeRef(provider="xplor", scope_type="account", scope_id="account-downtown"),
    )
    monkeypatch.setattr(scope_context_module, "has_runtime_scope_context", lambda _principal: False)
    monkeypatch.setattr(scope_context_module, "require_resolved_scope_leaf", AsyncMock(return_value=selected_path))
    monkeypatch.setattr(ScopedResourceBindingService, "list_bindings_for_path", AsyncMock(return_value=[]))
    clear_context()
    try:
        result = await knowledge_base_scope.resolve_requested_agent_knowledge_base_scope(
            db=_FakeDb(),
            agent_db_id="agent-db-id",
            agent_name="MainAgent",
            requested_kb_ids=None,
            current_user=_user("auth0|ordinary-user"),
            http_request=http_request,
        )
        projection = get_knowledge_base_scope()
    finally:
        clear_context()

    assert result is None
    assert projection is not None
    assert projection.authority.selected_path == selected_path


@pytest.mark.asyncio
async def test_parallel_scope_resolution_is_rebound_in_parent_execution_task():
    http_request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {}})
    current_user = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|scoped-reader"),
        tenant_name="syncly",
        runtime_provider="xplor",
        runtime_scope_path=({"provider": "xplor", "scopeType": "account", "scopeId": "account-downtown"},),
        runtime_effective_config={},
    )
    clear_context()
    try:
        task = asyncio.create_task(
            knowledge_base_scope.resolve_requested_agent_knowledge_base_scope(
                agent_db_id="agent-db-id",
                agent_name="MainAgent",
                requested_kb_ids=None,
                current_user=current_user,
                http_request=http_request,
            )
        )
        assert await task is None
        assert get_knowledge_base_scope() is None

        await knowledge_base_scope.bind_knowledge_base_scope_authority(http_request, current_user)
        projection = get_knowledge_base_scope()
    finally:
        clear_context()

    assert projection is not None
    assert projection.authority.selected_scope is not None
    assert projection.authority.selected_scope.scope_id == "account-downtown"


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
        require_available: bool,
    ):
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
