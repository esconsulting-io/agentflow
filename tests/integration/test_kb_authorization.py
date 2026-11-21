"""KB authorization on real tenant rows: chat-turn KB selection, direct-ID routes, and the create-time name check."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.api_errors import ApiError
from app.asgi import app
from app.endpoints.knowledge_base_scope import resolve_agent_knowledge_base_scope
from app.endpoints.knowledge_bases.authorization import resolve_history_for_rewrite
from app.endpoints.knowledge_bases.processors import validate_kb_config
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE, get_current_user
from config.settings import DEFAULT_EMBEDDING_MODEL
from framework.database.connection import get_async_session, get_database
from framework.database.migration_models import Agent as AgentModel, AgentKnowledgeBases, KnowledgeBaseModel
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.plugins.contracts import ScopeRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.integration.test_kb_source_custody import _register, _source
from tests.integration.test_kb_source_inventory import _set_access, _with_denials

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.fixture
def forbid_kb_loads(monkeypatch):
    """Authorization reads metadata rows only; loading or connecting a KB is a regression."""

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("KB authorization must not load or initialize a knowledge base")

    monkeypatch.setattr(KnowledgeBase, "initialize", forbidden)
    monkeypatch.setattr(KnowledgeBase, "load_from_database", forbidden)


async def _agent_with_kbs(kbs: list[KnowledgeBaseModel], *, assigned: list[KnowledgeBaseModel]) -> str:
    agent_id = str(uuid4())
    db = await get_database()
    async with db.async_session_factory() as session:
        session.add(AgentModel(id=agent_id, name=f"KbAuthz{agent_id[:8]}", is_system_agent=False))
        session.add_all(kbs)
        await session.flush()
        session.add_all(AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=kb.id) for kb in assigned)
        await session.commit()
    return agent_id


def _kb(name: str, **columns) -> KnowledgeBaseModel:
    return KnowledgeBaseModel(id=uuid4(), name=name, config={}, **{"is_public": True, **columns})


async def _authorize(agent_id: str, kb_ids: list[str], principal):
    return await resolve_agent_knowledge_base_scope(
        db=await get_database(),
        agent_db_id=agent_id,
        agent_name="KbAuthz",
        requested_kb_ids=kb_ids,
        current_user=principal,
    )


@pytest.mark.parametrize("kb_count", [1, 50])
async def test_chat_turn_kb_authorization_reads_two_statements_at_any_kb_count(
    processing_tenant, forbid_kb_loads, kb_count
):
    """Fails when chat-turn authorization loads requested KBs one by one instead of in one metadata read."""
    kbs = [_kb(f"Readable {index}") for index in range(kb_count)]
    agent_id = await _agent_with_kbs(kbs, assigned=kbs)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("kb-authz-reader"), tenant_name=processing_tenant
    )
    requested = [str(kb.id) for kb in kbs]
    db = await get_database()
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await _authorize(agent_id, requested, principal) == requested
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)

    assert len(statements) == 2, statements
    assert "agent_knowledge_bases" in statements[0]
    assert "FROM knowledge_bases" in statements[1]


async def test_chat_turn_kb_authorization_refuses_unassigned_out_of_scope_and_unreadable_kbs(
    processing_tenant, forbid_kb_loads
):
    """Fails when a chat turn can search a KB its agent lacks, its scope excludes, or its caller cannot read."""
    reader = canonical_test_user_id("kb-authz-reader")
    readable = _kb("Readable")
    unassigned = _kb("Unassigned")
    private = _kb("Private", is_public=False, created_by_user_id=canonical_test_user_id("kb-authz-other"))
    own_private = _kb("Own private", is_public=False, created_by_user_id=reader)
    unavailable = _kb("Unavailable", available=False)
    scoped = _kb("Scoped", owner_provider="fake", owner_scope_type="account", owner_scope_id="athens")
    assigned = [readable, private, own_private, unavailable, scoped]
    agent_id = await _agent_with_kbs([*assigned, unassigned], assigned=assigned)
    principal = authenticated_principal_fixture(user_id=reader, tenant_name=processing_tenant)

    assert await _authorize(agent_id, [str(readable.id), str(own_private.id)], principal) == [
        str(readable.id),
        str(own_private.id),
    ]
    for requested, status_code, detail in [
        (
            [readable, unassigned],
            403,
            "One or more requested knowledge bases are not assigned to this agent. "
            f"Denied knowledge base IDs: {unassigned.id}",
        ),
        (
            [scoped],
            403,
            f"No requested knowledge bases are assigned to this agent. Denied knowledge base IDs: {scoped.id}",
        ),
        ([readable, private], 404, f"Knowledge base '{private.id}' not found."),
        ([unavailable], 404, f"Knowledge base '{unavailable.id}' not found."),
    ]:
        with pytest.raises(ApiError) as refused:
            await _authorize(agent_id, [str(kb.id) for kb in requested], principal)
        assert (refused.value.status_code, refused.value.body.message) == (status_code, detail)


async def test_chat_turn_kb_authorization_applies_signed_runtime_decisions(processing_tenant, forbid_kb_loads):
    """Fails when a KB disabled by the caller's signed runtime decisions is still searchable in chat."""
    kb = _kb("Scoped off", owner_provider="fake", owner_scope_type="account", owner_scope_id="athens")
    agent_id = await _agent_with_kbs([kb], assigned=[kb])
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id("kb-authz-reader"), tenant_name=processing_tenant
    )

    with pytest.raises(ApiError) as refused:
        await _authorize(agent_id, [str(kb.id)], _with_denials(owner, [str(kb.id)], resource_type="knowledge_base"))

    assert (refused.value.status_code, refused.value.body.message) == (404, f"Knowledge base '{kb.id}' not found.")
    assert await _authorize(agent_id, [str(kb.id)], _with_denials(owner, [])) == [str(kb.id)]


async def _request(principal, method: str, path: str):
    async def authenticated_user():
        return principal

    app.dependency_overrides[get_current_user] = authenticated_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.request(method, f"/api/v1/knowledge-bases{path}")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_delete_refuses_a_kb_the_signed_runtime_scope_disables(source_kb, processing_tenant, monkeypatch):
    """Fails when a runtime decision that disables a KB still lets its owner delete it."""
    kb, _database = source_kb
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id("kb-authz-owner"), tenant_name=processing_tenant
    )
    await _set_access(kb, owner, public=False, scope_id="athens")

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("Delete authorization must not initialize the KB")

    monkeypatch.setattr(KnowledgeBase, "initialize", forbidden)

    response = await _request(_with_denials(owner, [kb.id], resource_type="knowledge_base"), "DELETE", f"/{kb.id}")

    assert response.status_code == 404, response.text
    assert response.json()["code"] == "knowledge_base_not_found"
    async with get_async_session() as session:
        assert await session.scalar(sa.select(KnowledgeBaseModel.id).where(KnowledgeBaseModel.id == UUID(kb.id)))


@pytest.mark.parametrize(("public", "status_code"), [(False, 404), (True, 200)])
async def test_admin_scoped_machine_token_reads_only_public_or_delegated_kbs(
    source_kb, processing_tenant, public, status_code
):
    """Fails when a machine token's admin scope lets it read another user's private KB by id."""
    kb, _database = source_kb
    creator = authenticated_principal_fixture(
        user_id=canonical_test_user_id("kb-authz-creator"), tenant_name=processing_tenant
    )
    await _set_access(kb, creator, public=public)
    machine = authenticated_principal_fixture(
        user_id="kb-authz-machine",
        tenant_name=processing_tenant,
        principal_type="machine",
        token_scopes=("agentflow:admin",),
    )

    response = await _request(machine, "GET", f"/{kb.id}")

    assert response.status_code == status_code, response.text


async def test_kb_name_check_is_scoped_to_the_owner_and_counts_unavailable_kbs(processing_tenant):  # noqa: ARG001
    """Fails when a create reuses an active name in its owner scope, or is blocked by another scope's KB."""
    async with get_async_session() as session:
        session.add_all(
            [
                _kb("Policies", available=False),
                _kb("Handbook", owner_provider="fake", owner_scope_type="account", owner_scope_id="athens"),
                _kb("Archived", is_active=False),
            ]
        )
        await session.commit()
    account = ScopeRef(provider="fake", scope_type="account", scope_id="athens")
    other_account = ScopeRef(provider="fake", scope_type="account", scope_id="sparta")

    async def validate(name: str, owner_scope: ScopeRef | None) -> None:
        await validate_kb_config(
            name=name,
            description="",
            chunk_size=1000,
            overlap_percentage=0.15,
            vector_db_type="pgvector",
            owner_scope=owner_scope,
        )

    for name, owner_scope in [("Policies", None), ("Handbook", account)]:
        with pytest.raises(HTTPException) as duplicate:
            await validate(name, owner_scope)
        assert (duplicate.value.status_code, duplicate.value.detail) == (
            400,
            f"Knowledge base '{name}' already exists",
        )
    await validate("Handbook", None)
    await validate("Handbook", other_account)
    await validate("Policies", account)
    await validate("Archived", None)


async def test_query_rewrite_against_an_unreadable_conversation_is_not_found(processing_tenant):
    """Fails when query rewrite against a conversation the caller cannot read silently drops the history."""
    conversation_id = str(uuid4())

    with pytest.raises(ApiError) as missing:
        await resolve_history_for_rewrite(
            conversation_id=conversation_id,
            enable_query_rewrite=True,
            user_id=canonical_test_user_id("kb-authz-reader"),
        )

    assert (missing.value.status_code, missing.value.body.message) == (
        404,
        f"Conversation '{conversation_id}' not found.",
    )


_ATHENS = {"provider": "fake", "scopeType": "account", "scopeId": "athens"}


def _scoped_kb(name: str, **columns) -> KnowledgeBaseModel:
    return _kb(name, owner_provider="fake", owner_scope_type="account", owner_scope_id="athens", **columns)


def _verified_scope_principal(tenant: str, **updates):
    """A principal whose Athens scope ``get_execution_principal`` already verified; bindings come from the tenant DB."""
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("kb-authz-scoped"),
        tenant_name=tenant,
        runtime_provider="fake",
        runtime_scope_path=(_ATHENS,),
        **updates,
    )


def _governed_runtime_principal(tenant: str, kb_ids: list[str]):
    """A runtime-session token whose signed KB catalog is exactly ``kb_ids``."""
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("kb-authz-runtime"),
        tenant_name=tenant,
        token_use=RUNTIME_SESSION_TOKEN_USE,
        runtime_provider="fake",
        runtime_scope_path=(_ATHENS,),
        runtime_context={
            "effectiveConfigDetail": {
                "effectiveResourceBindings": [
                    {"resourceType": "knowledge_base", "resourceId": kb_id} for kb_id in kb_ids
                ],
                "governedResourceTypes": ["knowledge_base"],
                "resourceDecisions": [],
            }
        },
    )


async def _bind_to_athens(kb_ids: list[str]) -> None:
    async with get_async_session() as session:
        for kb_id in kb_ids:
            await session.execute(
                sa.text(
                    "INSERT INTO scoped_resource_bindings (provider, scope_type, scope_id, resource_type, resource_id) "
                    "VALUES ('fake', 'account', 'athens', 'knowledge_base', :kb_id)"
                ),
                {"kb_id": kb_id},
            )
        await session.commit()


async def test_delete_removes_the_kb_without_initializing_it_and_invalidates_caches(
    source_kb, processing_tenant, monkeypatch
):
    """Fails when deleting a KB loads its source, leaves its rows or chunks behind, or keeps cached agent trees."""
    from app.endpoints.knowledge_bases import delete as delete_endpoint

    kb, database = source_kb
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id("kb-authz-owner"), tenant_name=processing_tenant
    )
    await _set_access(kb, owner, public=False)

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("Delete must not initialize the KB source")

    monkeypatch.setattr(KnowledgeBase, "initialize", forbidden)
    monkeypatch.setattr(
        "framework.services.s3_service.get_s3_service",
        lambda _tenant: SimpleNamespace(delete_kb_files=AsyncMock(return_value=0)),
    )
    invalidations: list[dict] = []
    real_invalidate = delete_endpoint.invalidate_tenant_runtime_caches

    async def record_invalidation(**kwargs):
        invalidations.append(kwargs)
        await real_invalidate(**kwargs)

    monkeypatch.setattr(delete_endpoint, "invalidate_tenant_runtime_caches", record_invalidation)

    response = await _request(owner, "DELETE", f"/{kb.id}")

    assert response.status_code == 204, response.text
    assert invalidations == [{"tools": True, "operation": "knowledge base deletion"}]
    async with get_async_session() as session:
        assert (
            await session.scalar(sa.select(KnowledgeBaseModel.id).where(KnowledgeBaseModel.id == UUID(kb.id))) is None
        )
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM kb_documents WHERE kb_id = :kb_id"), {"kb_id": UUID(kb.id)}
            )
            == 0
        )


async def test_delete_refuses_a_kb_outside_an_empty_governed_runtime_catalog(source_kb, processing_tenant, monkeypatch):
    """Fails when a runtime token whose signed KB catalog is empty can delete a KB its scope owns."""
    from app.endpoints.knowledge_bases import delete as delete_endpoint

    kb, _database = source_kb
    principal = _governed_runtime_principal(processing_tenant, [])
    await _set_access(kb, principal, public=False, scope_id="athens")
    delete_resources = AsyncMock(side_effect=AssertionError("must not delete outside the signed KB catalog"))
    monkeypatch.setattr(delete_endpoint, "delete_kb_resources", delete_resources)

    response = await _request(principal, "DELETE", f"/{kb.id}")

    assert response.status_code == 404, response.text
    assert response.json()["code"] == "knowledge_base_not_found"
    delete_resources.assert_not_awaited()
    async with get_async_session() as session:
        assert await session.scalar(sa.select(KnowledgeBaseModel.id).where(KnowledgeBaseModel.id == UUID(kb.id)))


@pytest.mark.parametrize("bound", [True, False])
async def test_sources_route_follows_the_selected_scope_bindings(source_kb, processing_tenant, monkeypatch, bound):
    """Fails when a single-KB route serves a KB the selected scope's bindings switch off, or opens its index."""
    kb, _database = source_kb
    principal = _verified_scope_principal(processing_tenant)
    await _set_access(kb, principal, public=False, scope_id="athens")
    await _register(kb.id, [_source(kb.id, "doc-1")])
    if bound:
        await _bind_to_athens([kb.id])

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("Source listing authorization must not open the KB index")

    monkeypatch.setattr(KnowledgeBase, "initialize", forbidden)

    response = await _request(principal, "GET", f"/{kb.id}/sources")

    if bound:
        assert response.status_code == 200, response.text
        assert [source["document_id"] for source in response.json()["sources"]] == ["doc-1"]
    else:
        assert response.status_code == 404, response.text
        assert response.json()["code"] == "knowledge_base_not_found"


async def test_chat_turn_kb_authorization_follows_selected_scope_bindings(processing_tenant, forbid_kb_loads):
    """Fails when a chat turn can search an in-scope KB that the selected scope's bindings do not enable."""
    bound, unbound = _scoped_kb("Bound"), _scoped_kb("Unbound")
    agent_id = await _agent_with_kbs([bound, unbound], assigned=[bound, unbound])
    await _bind_to_athens([str(bound.id)])
    principal = _verified_scope_principal(processing_tenant)

    assert await _authorize(agent_id, [str(bound.id)], principal) == [str(bound.id)]
    with pytest.raises(ApiError) as refused:
        await _authorize(agent_id, [str(bound.id), str(unbound.id)], principal)
    assert (refused.value.status_code, refused.value.body.message) == (
        403,
        "One or more requested knowledge bases are not assigned to this agent. "
        f"Denied knowledge base IDs: {unbound.id}",
    )


async def test_chat_turn_kb_authorization_lets_admins_read_private_but_not_unavailable_kbs(
    processing_tenant, forbid_kb_loads
):
    """Fails when a tenant admin cannot search another user's private KB, or can search an unavailable one."""
    other = canonical_test_user_id("kb-authz-other")
    private = _kb("Private", is_public=False, created_by_user_id=other)
    unavailable = _kb("Unavailable", is_public=False, created_by_user_id=other, available=False)
    agent_id = await _agent_with_kbs([private, unavailable], assigned=[private, unavailable])
    admin = authenticated_principal_fixture(
        user_id=canonical_test_user_id("kb-authz-admin"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )

    assert await _authorize(agent_id, [str(private.id)], admin) == [str(private.id)]
    with pytest.raises(ApiError) as refused:
        await _authorize(agent_id, [str(unavailable.id)], admin)
    assert (refused.value.status_code, refused.value.body.message) == (
        404,
        f"Knowledge base '{unavailable.id}' not found.",
    )


async def test_chat_turn_kb_authorization_refuses_kbs_the_eval_attempt_does_not_select(
    processing_tenant, forbid_kb_loads, tmp_path, monkeypatch
):
    """Fails when an eval attempt can search an assigned KB outside its bound eval resources."""
    from framework.evals.context import EvalEnvironmentAttemptBinding, eval_attempt_binding_scope
    from framework.extensions.eval_environments import (
        EvalEnvironmentAttemptRequest,
        EvalEnvironmentAttemptResources,
        EvalEnvironmentContribution,
        eval_environment_registry,
    )

    selected, unselected = _kb("Selected"), _kb("Unselected")
    agent_id = await _agent_with_kbs([selected, unselected], assigned=[selected, unselected])
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("kb-authz-reader"), tenant_name=processing_tenant
    )
    root = tmp_path / "kb_authz_eval"
    root.mkdir()
    (root / "ENVIRONMENT.json").write_text("{}")
    monkeypatch.setattr(eval_environment_registry, "_environments", {})

    async def verify(*_args):
        return None

    async def resolve(*_args):
        raise AssertionError("authorization must not resolve eval KB sources")

    eval_environment_registry.register(
        EvalEnvironmentContribution(
            name="kb_authz_eval",
            environment_root=root,
            prepare_attempt=lambda _request: None,
            verify_attempt=verify,
            resolve_knowledge_source=resolve,
        )
    )
    binding = EvalEnvironmentAttemptBinding(
        EvalEnvironmentAttemptRequest("kb_authz_eval", processing_tenant, "owner", agent_id, "run", "attempt"),
        EvalEnvironmentAttemptResources((str(selected.id),), "lease", 1),
    )

    with eval_attempt_binding_scope(binding):
        assert await _authorize(agent_id, [str(selected.id)], principal) == [str(selected.id)]
        with pytest.raises(ApiError) as refused:
            await _authorize(agent_id, [str(selected.id), str(unselected.id)], principal)
    assert (refused.value.status_code, refused.value.body.message) == (
        404,
        f"Knowledge base '{unselected.id}' not found.",
    )


async def test_chat_turn_kb_authorization_follows_a_governed_runtime_catalog(processing_tenant, forbid_kb_loads):
    """Fails when a runtime token can search an assigned, in-scope KB missing from its signed KB catalog."""
    signed, unsigned = _scoped_kb("Signed"), _scoped_kb("Unsigned")
    agent_id = await _agent_with_kbs([signed, unsigned], assigned=[signed, unsigned])
    principal = _governed_runtime_principal(processing_tenant, [str(signed.id)])

    assert await _authorize(agent_id, [str(signed.id)], principal) == [str(signed.id)]
    with pytest.raises(ApiError) as refused:
        await _authorize(agent_id, [str(unsigned.id)], principal)
    assert (refused.value.status_code, refused.value.body.message) == (
        403,
        f"No requested knowledge bases are assigned to this agent. Denied knowledge base IDs: {unsigned.id}",
    )


@pytest.fixture
def searchable_kb_policy(monkeypatch):
    """Enable the embedding model a loaded KB's search runtime needs; the search itself is keyword-only."""
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={DEFAULT_EMBEDDING_MODEL}))


async def _search(principal, kb_ids: list[str]):
    async def authenticated_user():
        return principal

    app.dependency_overrides[get_current_user] = authenticated_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.post(
                "/api/v1/knowledge-bases/search",
                json={"query": "policy", "search_type": "keyword", "kb_ids": kb_ids},
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def _assert_refused(response) -> None:
    assert (response.status_code, response.json()["code"]) == (404, "knowledge_bases_unavailable"), response.text


@pytest.mark.parametrize("bound", [True, False])
async def test_multi_kb_search_follows_the_selected_scope_bindings(
    source_kb, processing_tenant, searchable_kb_policy, bound
):
    """Fails when multi-KB search serves an in-scope KB that the selected scope's bindings switch off."""
    kb, _database = source_kb
    principal = _verified_scope_principal(processing_tenant)
    await _set_access(kb, principal, public=False, scope_id="athens")
    if bound:
        await _bind_to_athens([kb.id])

    response = await _search(principal, [kb.id])

    if bound:
        assert response.status_code == 200, response.text
        assert response.json()["search_metadata"]["fusion_method"] == "reciprocal_rank_fusion"
    else:
        _assert_refused(response)


async def test_multi_kb_search_follows_a_governed_runtime_catalog(source_kb, processing_tenant, searchable_kb_policy):
    """Fails when a runtime token can search an in-scope KB missing from its signed KB catalog."""
    kb, _database = source_kb
    principal = _governed_runtime_principal(processing_tenant, [kb.id])
    await _set_access(kb, principal, public=True, scope_id="athens")
    unsigned = _scoped_kb("Unsigned")
    async with get_async_session() as session:
        session.add(unsigned)
        await session.commit()

    assert (await _search(principal, [kb.id])).status_code == 200
    _assert_refused(await _search(principal, [kb.id, str(unsigned.id)]))


def _with_decisions(principal, decisions: list[tuple[str, bool]]):
    """A runtime-session principal at Athens with signed KB decisions ``(resource_id, enabled)``."""
    return principal.model_copy(
        update={
            "token_use": RUNTIME_SESSION_TOKEN_USE,
            "runtime_provider": "fake",
            "runtime_scope_path": (_ATHENS,),
            "runtime_context": {
                "effectiveConfigDetail": {
                    "resourceDecisions": [
                        {
                            "version": "v1",
                            "registered": True,
                            "strategy": "partitioned",
                            "resource_type": "knowledge_base",
                            "resource_id": resource_id,
                            "binding_action": "add" if enabled else "remove",
                            "enabled": enabled,
                            "binding_document": {},
                            "scope_type": "account",
                            "scope_id": "athens",
                        }
                        for resource_id, enabled in decisions
                    ]
                }
            },
        }
    )


async def test_multi_kb_search_applies_runtime_decisions_by_name_and_by_id(
    source_kb, processing_tenant, searchable_kb_policy
):
    """Fails when a KB disabled by name is searchable, or an explicit enable by id does not win over the name."""
    kb, _database = source_kb
    reader = authenticated_principal_fixture(
        user_id=canonical_test_user_id("kb-authz-reader"), tenant_name=processing_tenant
    )
    await _set_access(kb, reader, public=True, scope_id="athens")

    _assert_refused(await _search(_with_decisions(reader, [(kb.name, False)]), [kb.id]))
    enabled_by_id = await _search(_with_decisions(reader, [(kb.name, False), (kb.id, True)]), [kb.id])
    assert enabled_by_id.status_code == 200, enabled_by_id.text


async def test_multi_kb_search_lets_tenant_admins_search_unavailable_kbs(
    source_kb, processing_tenant, searchable_kb_policy
):
    """Fails when a tenant admin cannot search an unavailable KB, as the single-KB route allows, or a non-admin
    reader can."""
    kb, _database = source_kb
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id("kb-authz-other"), tenant_name=processing_tenant
    )
    await _set_access(kb, owner, public=True, available=False)
    admin = authenticated_principal_fixture(
        user_id=canonical_test_user_id("kb-authz-admin"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )
    reader = authenticated_principal_fixture(
        user_id=canonical_test_user_id("kb-authz-reader"), tenant_name=processing_tenant
    )

    admin_search = await _search(admin, [kb.id])
    assert admin_search.status_code == 200, admin_search.text
    _assert_refused(await _search(reader, [kb.id]))
