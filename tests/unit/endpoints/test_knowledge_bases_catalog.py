"""Agent knowledge base assignment (``GET`` / ``PUT`` / ``DELETE /agents/{agent_id}/knowledge-bases``)."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from agentflow_core.agent_tool_requirements import RequiredResourceError
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import agent_assignment_routes, knowledge_bases_catalog as catalog
from agentflow_core.app.endpoints.knowledge_bases import authorization
from agentflow_core.app.endpoints.knowledge_bases.api_errors import KnowledgeBaseNotFound
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.database.base import AgentRef
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.catalog import KnowledgeBaseCatalogEntry
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

KB_ID = UUID("00000000-0000-4000-8000-0000000000a1")
AGENT = AgentRef(id="agent-db-id", name="MainAgent")


def _request() -> Request:
    return Request({"type": "http", "headers": []})


def _user(*, admin: bool = False) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|kb-user"),
        email="kb-user@example.com",
        tenant_name="test-tenant",
        token_scopes=["agentflow:admin"] if admin else [],
    )


def _scoped_user(*, admin: bool = False) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|kb-user"),
        email="kb-user@example.com",
        tenant_name="test-tenant",
        token_scopes=["agentflow:admin"] if admin else [],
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


@pytest.fixture(autouse=True)
def isolate_owner_projection_boundary(monkeypatch):
    # These tests own signed-resource decisions and assignment behavior; the owner
    # projection has separate API/PostgreSQL and scaling coverage.
    monkeypatch.setattr(catalog, "resolve_knowledge_base_scope", AsyncMock(return_value=None))
    monkeypatch.setattr(catalog, "knowledge_base_assignment_authorizer", AsyncMock(return_value="authorizer"))


@pytest.fixture
def catalog_rows(monkeypatch) -> AsyncMock:
    """Catalog rows for every requested KB, each summarized as ``summary:<id>``."""
    catalog_rows = AsyncMock(
        side_effect=lambda _session, **kwargs: [{"id": kb_id} for kb_id in kwargs["params"]["kb_ids"]]
    )
    monkeypatch.setattr(catalog, "knowledge_base_owner_scope_path", AsyncMock(return_value=None))
    monkeypatch.setattr(catalog, "read_catalog_rows", catalog_rows)
    monkeypatch.setattr(
        catalog,
        "knowledge_base_summaries",
        AsyncMock(side_effect=lambda rows, **_kwargs: [f"summary:{row['id']}" for row in rows]),
    )
    return catalog_rows


async def test_agent_kb_listing_reads_the_agents_assignments_under_the_read_policy(monkeypatch, catalog_rows):
    captured: dict[str, object] = {}

    async def _list_knowledge_bases(**kwargs):
        captured.update(kwargs)
        return [KnowledgeBaseCatalogEntry(id="kb-1", name="Knowledge", description="Assigned KB")]

    monkeypatch.setattr(catalog, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(catalog, "list_knowledge_bases", _list_knowledge_bases)
    session = object()

    result = await catalog._list_agent_knowledge_bases(AGENT, _user(), False, session, request=_request())

    assert captured["agent_id"] == "agent-db-id"
    assert captured["enforce_read_policy"] is True
    assert captured["include_unavailable"] is False
    assert captured["session"] is session
    assert result == ["summary:kb-1"]
    assert catalog_rows.await_args.args[0] is session


async def test_agent_kb_listing_hides_signed_scope_denials(monkeypatch, catalog_rows) -> None:
    monkeypatch.setattr(catalog, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        catalog,
        "list_knowledge_bases",
        AsyncMock(return_value=[KnowledgeBaseCatalogEntry(id="kb-denied", name="Denied", description=None)]),
    )

    result = await catalog._list_agent_knowledge_bases(AGENT, _scoped_user(), False, object(), request=_request())

    assert result == []
    catalog_rows.assert_not_awaited()


async def test_agent_kb_listing_keeps_owned_kb_in_selected_scope(monkeypatch, catalog_rows) -> None:
    owner = ScopeRef(provider="external", scope_type="account", scope_id="account-1")
    monkeypatch.setattr(catalog, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        catalog,
        "list_knowledge_bases",
        AsyncMock(
            return_value=[KnowledgeBaseCatalogEntry(id="kb-owned", name="Owned", description=None, owner_scope=owner)]
        ),
    )
    context = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority((owner,)),
        effective_kb_ids=frozenset({"kb-owned"}),
        exact_projection=True,
    )
    monkeypatch.setattr(catalog, "resolve_knowledge_base_scope", AsyncMock(return_value=context))
    monkeypatch.setattr(catalog, "runtime_resource_is_enabled", lambda *_args, **_kwargs: True)

    result = await catalog._list_agent_knowledge_bases(AGENT, _scoped_user(), False, object(), request=_request())

    assert result == ["summary:kb-owned"]


async def test_summaries_keep_the_assignment_order(monkeypatch) -> None:
    rows = [{"id": "kb-2"}, {"id": "kb-1"}]
    monkeypatch.setattr(catalog, "knowledge_base_owner_scope_path", AsyncMock(return_value=None))
    monkeypatch.setattr(catalog, "read_catalog_rows", AsyncMock(return_value=rows))
    build = AsyncMock(side_effect=lambda ordered, **_kwargs: [row["id"] for row in ordered])
    monkeypatch.setattr(catalog, "knowledge_base_summaries", build)

    result = await catalog._summaries(
        ["kb-1", "kb-2", "kb-gone"], request=_request(), current_user=_user(), is_tenant_admin=False, session=object()
    )

    assert result == ["kb-1", "kb-2"]


async def test_agent_kb_assignment_authorizes_then_attaches_with_scope_guard(monkeypatch, catalog_rows):
    session = object()

    @asynccontextmanager
    async def session_factory():
        yield session

    db = SimpleNamespace(async_session_factory=session_factory)
    monkeypatch.setattr(catalog, "AgentCatalogStore", lambda owner: owner)
    monkeypatch.setattr(catalog, "get_database", AsyncMock(return_value=db))
    authorize = AsyncMock(return_value=KnowledgeBaseCatalogEntry(id=str(KB_ID), name="Knowledge", description=None))
    monkeypatch.setattr(catalog, "get_authorized_kb_from_database", authorize)
    attach = AsyncMock()
    monkeypatch.setattr(catalog, "attach_agent_resource_with_required_tools", attach)
    runtime_cache = AsyncMock()
    monkeypatch.setattr(catalog, "invalidate_agent_resource_runtime_cache", runtime_cache)
    monkeypatch.setattr(catalog, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    result = await catalog._assign_knowledge_base(AGENT, KB_ID, _user(admin=True), request=_request())

    assert result == f"summary:{KB_ID}"
    assert authorize.await_args.kwargs == {"request": ANY, "management": True}
    attach.assert_awaited_once_with(
        db,
        "agent-db-id",
        resource_type="knowledge_base",
        resource_id=str(KB_ID),
        authorize_kb_assignment="authorizer",
    )
    runtime_cache.assert_awaited_once_with("agent-db-id", tools=True, operation="knowledge base attachment")
    # The returned summary is read on a session the endpoint opens itself.
    assert catalog_rows.await_args.args[0] is session


async def test_agent_kb_assignment_rejects_unreadable_or_unavailable_kb_as_not_found(monkeypatch):
    monkeypatch.setattr(
        catalog,
        "get_authorized_kb_from_database",
        AsyncMock(side_effect=KnowledgeBaseNotFound(str(KB_ID))),
    )
    attach = AsyncMock()
    monkeypatch.setattr(catalog, "attach_agent_resource_with_required_tools", attach)

    with pytest.raises(ApiError) as exc:
        await catalog._assign_knowledge_base(AGENT, KB_ID, _user(admin=True), request=_request())

    assert exc.value.status_code == 404
    assert exc.value.code == "knowledge_base_not_found"
    attach.assert_not_awaited()


@pytest.mark.parametrize("operation", ["assign", "unassign"])
async def test_signed_scope_denial_is_not_found_without_mutation(monkeypatch, operation: str) -> None:
    # The real authorization helper runs; only the row load is stubbed.
    monkeypatch.setattr(
        authorization,
        "load_knowledge_base_without_initialization",
        AsyncMock(return_value=KnowledgeBaseCatalogEntry(id=str(KB_ID), name="Denied", description=None)),
    )
    # No selected owner scope: the signed runtime decisions alone refuse the KB.
    monkeypatch.setattr(authorization, "resolve_knowledge_base_scope", AsyncMock(return_value=None))
    database = AsyncMock(side_effect=AssertionError("must not touch assignments outside signed KB scope"))
    monkeypatch.setattr(catalog, "get_database", database)
    callable_ = catalog._assign_knowledge_base if operation == "assign" else catalog._unassign_knowledge_base

    with pytest.raises(ApiError) as exc_info:
        await callable_(AGENT, KB_ID, _scoped_user(admin=True), request=_request())

    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "knowledge_base_not_found"
    database.assert_not_awaited()


async def test_agent_kb_unassignment_allows_an_unavailable_assigned_kb(monkeypatch) -> None:
    db = SimpleNamespace(unassign_knowledge_base=AsyncMock(return_value=True))
    authorize = AsyncMock(
        return_value=KnowledgeBaseCatalogEntry(id=str(KB_ID), name="Unavailable", description=None, available=False)
    )
    monkeypatch.setattr(catalog, "AgentCatalogStore", lambda owner: owner)
    monkeypatch.setattr(catalog, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(catalog, "get_authorized_kb_from_database", authorize)
    runtime_cache = AsyncMock()
    monkeypatch.setattr(catalog, "invalidate_agent_resource_runtime_cache", runtime_cache)
    monkeypatch.setattr(catalog, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    await catalog._unassign_knowledge_base(AGENT, KB_ID, _user(admin=True), request=_request())

    assert authorize.await_args.kwargs == {"request": ANY, "management": True}
    db.unassign_knowledge_base.assert_awaited_once_with("agent-db-id", str(KB_ID))
    runtime_cache.assert_awaited_once_with("agent-db-id", tools=False, operation="knowledge base detachment")


async def test_unassigning_a_kb_that_is_not_assigned_is_a_no_op(monkeypatch) -> None:
    db = SimpleNamespace(unassign_knowledge_base=AsyncMock(return_value=False))
    monkeypatch.setattr(catalog, "AgentCatalogStore", lambda owner: owner)
    monkeypatch.setattr(catalog, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(catalog, "get_authorized_kb_from_database", AsyncMock())
    runtime_cache = AsyncMock()
    monkeypatch.setattr(catalog, "invalidate_agent_resource_runtime_cache", runtime_cache)

    await catalog._unassign_knowledge_base(AGENT, KB_ID, _user(admin=True), request=_request())

    runtime_cache.assert_not_awaited()


async def test_unassigning_a_kb_another_selection_requires_is_a_conflict(monkeypatch) -> None:
    db = SimpleNamespace(
        unassign_knowledge_base=AsyncMock(side_effect=RequiredResourceError("Required by tool 'retrieval'"))
    )
    monkeypatch.setattr(catalog, "AgentCatalogStore", lambda owner: owner)
    monkeypatch.setattr(catalog, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(catalog, "get_authorized_kb_from_database", AsyncMock())
    runtime_cache = AsyncMock()
    monkeypatch.setattr(catalog, "invalidate_agent_resource_runtime_cache", runtime_cache)

    with pytest.raises(ApiError) as exc_info:
        await catalog._unassign_knowledge_base(AGENT, KB_ID, _user(admin=True), request=_request())

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "knowledge_base_assignment_conflict"
    runtime_cache.assert_not_awaited()


async def test_agent_kb_assignment_409_leaves_caches_untouched(monkeypatch):
    monkeypatch.setattr(catalog, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(catalog, "get_authorized_kb_from_database", AsyncMock())
    monkeypatch.setattr(
        catalog,
        "attach_agent_resource_with_required_tools",
        AsyncMock(side_effect=ValueError("Required tools are missing or inactive: retrieval")),
    )
    monkeypatch.setattr(
        catalog,
        "invalidate_agent_resource_runtime_cache",
        AsyncMock(side_effect=AssertionError("nothing changed, nothing to invalidate")),
    )
    monkeypatch.setattr(
        catalog,
        "invalidate_tenant_prompt_block_cache",
        lambda _tenant: pytest.fail("nothing changed, prompt cache must stay untouched"),
    )

    with pytest.raises(ApiError) as exc:
        await catalog._assign_knowledge_base(AGENT, KB_ID, _user(admin=True), request=_request())

    assert exc.value.status_code == 409
    assert exc.value.code == "knowledge_base_assignment_conflict"
    assert "Required tools are missing or inactive" in exc.value.message


@pytest.fixture
def catalog_client(monkeypatch) -> TestClient:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(catalog.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: _user(admin=True)
    # MainAgent is code-defined: it has no creator, so only a tenant admin changes it.
    monkeypatch.setattr(
        agent_assignment_routes,
        "load_visible_agent_config",
        AsyncMock(return_value=AgentConfig(id=AGENT.id, name=AGENT.name, is_system_agent=True)),
    )
    return TestClient(app)


def test_routes_hand_the_request_to_the_kb_callables_and_unassign_is_idempotent(monkeypatch, catalog_client) -> None:
    authorize = AsyncMock()
    monkeypatch.setattr(catalog, "get_authorized_kb_from_database", authorize)
    monkeypatch.setattr(catalog, "AgentCatalogStore", lambda owner: owner)
    monkeypatch.setattr(
        catalog,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(unassign_knowledge_base=AsyncMock(return_value=False))),
    )

    response = catalog_client.delete(f"/api/v1/agents/MainAgent/knowledge-bases/{KB_ID}")

    assert response.status_code == 204
    assert isinstance(authorize.await_args.kwargs["request"], Request)


def test_non_admin_cannot_change_assignments(monkeypatch, catalog_client) -> None:
    catalog_client.app.dependency_overrides[get_current_user] = lambda: _user()
    authorize = AsyncMock()
    monkeypatch.setattr(catalog, "get_authorized_kb_from_database", authorize)

    response = catalog_client.put(f"/api/v1/agents/MainAgent/knowledge-bases/{KB_ID}")

    assert response.status_code == 403
    assert response.json()["code"] == "agent_configuration_forbidden"
    authorize.assert_not_awaited()
