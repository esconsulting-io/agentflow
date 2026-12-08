"""The management source API must expose retained originals without leaking denied files or doing ingest I/O."""

from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.asgi import app
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE, get_current_user
from framework.database.connection import get_async_session, get_database
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.source_files import read_source_file_page
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.vector_store import document_chunks, ranked_chunks
from tests.integration.test_kb_source_custody import _register, _source, _write

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.mark.parametrize("search_type", ["keyword", "semantic"])
async def test_source_search_uses_stored_identity_before_ranking(source_kb, search_type):
    """Stale JSON identity cannot redirect a file-scoped search or coerce numeric IDs."""
    kb, database = source_kb
    sources = [_source(kb.id, "1"), _source(kb.id, "2")]
    versions = await _register(kb.id, sources)
    for source, version in zip(sources, versions, strict=True):
        await _write(database, source, version)
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                "UPDATE kb_documents SET chunk_metadata = jsonb_set(chunk_metadata, '{document_id}', "
                "to_jsonb(CASE document_id WHEN '1' THEN '2' ELSE '1' END)) WHERE kb_id = :kb_id"
            ),
            {"kb_id": UUID(kb.id)},
        )
        await session.commit()

    cases = [
        ("1", {"1"}),
        ({"$eq": "1"}, {"1"}),
        ({"$ne": "1"}, {"2"}),
        ({"$in": ["1", 2]}, {"1"}),
        ({"$nin": ["1"]}, {"2"}),
        ({"$gte": "2"}, {"2"}),
        ({"$exists": True}, {"1", "2"}),
        ({"$exists": False}, set()),
        (1, set()),
    ]
    for condition, expected in cases:
        filters = {"document_id": condition}
        results = (
            await ranked_chunks(
                database,
                search_type="keyword",
                query="evidence",
                top_k=1 if len(expected) == 1 else 5,
                metadata_filters=filters,
            )
            if search_type == "keyword"
            else await ranked_chunks(
                database, search_type="semantic", query_embedding=[0.1] * 1536, top_k=5, metadata_filters=filters
            )
        )
        assert {document.metadata["document_id"] for document, _score in results} == expected, condition


async def test_filename_search_is_literal_and_filters_before_page_and_count(source_kb):
    """Filename text cannot widen into a LIKE wildcard or expose denied matching sources."""
    kb, _database = source_kb
    sources = [
        _source(kb.id, "a-denied", filename="CSF_100%.pdf"),
        _source(kb.id, "b-literal", filename="CSF_100%.pdf"),
        _source(kb.id, "c-lookalike", filename="CSFx100other.pdf"),
        _source(kb.id, "d-unrelated", filename="Other.pdf"),
    ]
    await _register(kb.id, sources)
    page = await read_source_file_page(
        kb_id=UUID(kb.id),
        filename_query="csf_100%",
        limit=1,
        denied_document_ids=("a-denied",),
    )
    assert [source.document_id for source in page.sources] == ["b-literal"]
    assert page.total_count == 1
    assert page.has_more is False
    assert page.next_cursor is None


@pytest.fixture
def source_owner(processing_tenant, monkeypatch):
    async def forbid_initialization(*_args, **_kwargs):
        raise AssertionError("A management read cannot initialize or ingest an index")

    monkeypatch.setattr(KnowledgeBase, "initialize", forbid_initialization)
    return authenticated_principal_fixture(user_id="auth0|source-owner", tenant_name=processing_tenant)


async def _set_access(kb, owner, *, public=True, available=True, scope_id=None):
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                "UPDATE knowledge_bases SET created_by_user_id=:owner, is_public=:public, available=:available, "
                "owner_provider=:provider, owner_scope_type=:scope_type, owner_scope_id=:scope_id "
                "WHERE id=:id"
            ),
            {
                "id": UUID(kb.id),
                "owner": owner.user_id,
                "public": public,
                "available": available,
                "provider": "fake" if scope_id else None,
                "scope_type": "account" if scope_id else None,
                "scope_id": scope_id,
            },
        )
        await session.commit()


async def _get(kb_id, principal, **params):
    async def authenticated_user():
        return principal

    app.dependency_overrides[get_current_user] = authenticated_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.get(f"/api/v1/knowledge-bases/{kb_id}/sources", params=params)
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def _with_denials(principal, resource_ids, *, resource_type="managed_file"):
    return principal.model_copy(
        update={
            "token_use": RUNTIME_SESSION_TOKEN_USE,
            "runtime_provider": "fake",
            "runtime_scope_path": ({"provider": "fake", "scopeType": "account", "scopeId": "athens"},),
            "runtime_context": {
                "effectiveConfigDetail": {
                    "resourceDecisions": [
                        {
                            "version": "v1",
                            "registered": True,
                            "strategy": "partitioned",
                            "resource_type": resource_type,
                            "resource_id": resource_id,
                            "binding_action": "remove",
                            "enabled": False,
                            "binding_document": {},
                            "scope_type": "account",
                            "scope_id": "athens",
                        }
                        for resource_id in resource_ids
                    ]
                }
            },
        }
    )


@pytest.mark.parametrize("source_count", [1, 128])
async def test_source_api_filters_before_pagination_and_counts_in_two_reads(source_kb, source_owner, source_count):
    """Denied names/IDs cannot leak through totals or cursors; failed and unnamed originals survive in bounded I/O."""
    kb, database = source_kb
    await _set_access(kb, source_owner, scope_id="athens")
    sources = [_source(kb.id, f"doc-{index:04}") for index in range(source_count)]
    versions = await _register(kb.id, sources)
    await _write(database, sources[0], versions[0])
    hidden = [
        _source(kb.id, "a-hidden-id"),
        _source(kb.id, "b-hidden-name", filename="hidden-name.pdf"),
        _source(kb.id, "c-hidden-path").model_copy(update={"source_file": "hidden-path.pdf"}),
        _source(kb.id, "removed"),
    ]
    hidden_versions = await _register(kb.id, hidden)
    await database.retire_source(version=hidden_versions[-1])
    unnamed = _source(kb.id, "unnamed", filename=None)
    unnamed_version = (await _register(kb.id, [unnamed]))[0]
    await database.publish_empty_source(
        version=unnamed_version, s3_key=unnamed.object_key, source_file=unnamed.source_file, file_hash="a" * 64
    )
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                "UPDATE kb_source_files SET state='failed', error_message='Internal provider diagnostic' "
                "WHERE kb_id=:id AND document_id=:document_id"
            ),
            {"id": UUID(kb.id), "document_id": sources[-1].document_id},
        )
        await session.commit()
    principal = _with_denials(
        source_owner,
        [f"{kb.id}/a-hidden-id", "hidden-name.pdf", "hidden-path.pdf", f"{uuid4()}/{sources[0].document_id}"],
    )
    before = (await read_source_file_page(kb_id=UUID(kb.id), limit=1000)).sources
    db = await get_database()
    statements = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        response = await _get(kb.id, principal, limit=17)
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert response.status_code == 200, response.text
    assert len(statements) == 2, statements
    body = response.json()
    assert body["kb_id"] == kb.id and body["total_count"] == source_count + 1
    assert body["processing_count"] == max(source_count - 2, 0)
    expected_ids = [source.document_id for source in sources] + ["unnamed"]
    observed = [source["document_id"] for source in body["sources"]]
    assert observed == expected_ids[:17]
    fields = {
        "document_id",
        "original_filename",
        "media_type",
        "size_bytes",
        "state",
        "generation",
        "published_generation",
        "chunk_count",
        "created_at",
        "updated_at",
    }
    assert all(set(source) == fields for source in body["sources"])
    while body["has_more"]:
        assert body["next_cursor"] == observed[-1]
        response = await _get(kb.id, principal, after=body["next_cursor"], limit=17)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total_count"] == source_count + 1
        observed.extend(source["document_id"] for source in body["sources"])
    assert observed == expected_ids and body["next_cursor"] is None
    assert body["sources"][-1]["original_filename"] is None
    assert (body["sources"][-1]["state"], body["sources"][-1]["chunk_count"]) == ("empty", 0)
    after = await _get(kb.id, principal, after="zzzz")
    assert after.status_code == 200
    assert after.json() == {
        "kb_id": kb.id,
        "sources": [],
        "total_count": source_count + 1,
        "processing_count": max(source_count - 2, 0),
        "has_more": False,
        "next_cursor": None,
    }
    assert (await read_source_file_page(kb_id=UUID(kb.id), limit=1000)).sources == before


@pytest.mark.parametrize(
    ("public", "available", "caller", "expected"),
    [
        (False, False, "owner", 200),
        (False, False, "admin", 200),
        (False, True, "other", 404),
        (True, True, "other", 200),
        (True, False, "other", 404),
        (True, True, "denied", 404),
        (True, True, "foreign_scope", 404),
    ],
)
async def test_empty_source_api_keeps_owner_public_admin_and_runtime_boundaries(
    source_kb, source_owner, processing_tenant, public, available, caller, expected
):
    """An empty paused KB stays recoverable to its owner without exposing it outside read or scope authority."""
    kb, database = source_kb
    await _set_access(
        kb, source_owner, public=public, available=available, scope_id="athens" if caller == "denied" else None
    )
    source = _source(kb.id, "empty")
    version = (await _register(kb.id, [source]))[0]
    await database.publish_empty_source(
        version=version, s3_key=source.object_key, source_file=source.source_file, file_hash="a" * 64
    )
    principal = source_owner
    if caller in {"other", "admin"}:
        principal = authenticated_principal_fixture(
            user_id="auth0|other-reader",
            tenant_name=processing_tenant,
            token_scopes=("agentflow:admin",) if caller == "admin" else (),
        )
    elif caller == "denied":
        principal = _with_denials(source_owner, [kb.id], resource_type="knowledge_base")
    elif caller == "foreign_scope":
        async with get_async_session() as session:
            await session.execute(
                sa.text(
                    "UPDATE knowledge_bases SET owner_provider='fake', owner_scope_type='account', "
                    "owner_scope_id='foreign' WHERE id=:id"
                ),
                {"id": UUID(kb.id)},
            )
            await session.commit()
    response = await _get(kb.id, principal)
    assert response.status_code == expected, response.text
    if expected == 200:
        body = response.json()
        assert body["total_count"] == 1 and body["sources"][0]["state"] == "empty"
        assert body["sources"][0]["generation"] == str(version.generation)
    else:
        assert response.json()["code"] == "knowledge_base_not_found"


@pytest.mark.parametrize("inventory", ["legacy", "removed"])
async def test_source_api_distinguishes_legacy_and_removed_inventory_without_repairs(
    source_kb, source_owner, inventory
):
    """A chunk-only legacy KB needs explicit adoption; a managed KB whose last source was removed is still readable."""
    kb, database = source_kb
    await _set_access(kb, source_owner)
    source = _source(kb.id, "removed")
    if inventory == "legacy":
        await _write(database, source, None)
    else:
        version = (await _register(kb.id, [source]))[0]
        await database.retire_source(version=version)
    response = await _get(kb.id, source_owner)
    if inventory == "legacy":
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "source_inventory_untracked"
        assert (await document_chunks(database.kb_id, source.document_id))[0].content == "Original searchable evidence"
        assert (await read_source_file_page(kb_id=UUID(kb.id))).sources == []
    else:
        assert response.status_code == 200, response.text
        assert response.json() == {
            "kb_id": kb.id,
            "sources": [],
            "total_count": 0,
            "processing_count": 0,
            "has_more": False,
            "next_cursor": None,
        }


async def test_source_api_never_projects_another_kbs_originals(source_kb, source_owner, processing_tenant):
    """A same-tenant source list cannot leak another KB's names, metadata, totals, or cursors."""
    kb, _database = source_kb
    await _set_access(kb, source_owner)
    await _register(kb.id, [_source(kb.id, "owned")])
    foreign = make_knowledge_base(
        name=f"private-{uuid4()}", description="Private source fixture", tenant=processing_tenant
    )
    await foreign.save_to_database()
    try:
        await _register(foreign.id, [_source(foreign.id, "foreign", filename="Private contract.pdf")])
        response = await _get(kb.id, source_owner, limit=1)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total_count"] == 1 and body["has_more"] is False and body["next_cursor"] is None
        assert [source["document_id"] for source in body["sources"]] == ["owned"]
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id=:id"), {"id": UUID(foreign.id)})
            await session.commit()


@pytest.mark.parametrize(
    ("params", "error"),
    [
        ({"limit": 0}, "greater_than_equal"),
        ({"limit": 1001}, "less_than_equal"),
        ({"after": " padded "}, "invalid_source_cursor"),
        ({"after": ""}, "string_too_short"),
    ],
)
async def test_source_api_rejects_invalid_page_requests(source_kb, source_owner, params, error):
    kb, _database = source_kb
    await _set_access(kb, source_owner)
    response = await _get(kb.id, source_owner, **params)
    assert response.status_code == 422, response.text
    if error == "invalid_source_cursor":
        assert response.json() == {
            "request_id": response.headers["X-Request-ID"],
            "code": error,
            "message": "Use an exact cursor.",
            "details": None,
            "detail": "Use an exact cursor.",
        }
    else:
        assert response.json()["code"] == "request_invalid"
        errors = response.json()["details"]["errors"]
        assert [(item["type"], item["loc"]) for item in errors] == [(error, ["query", next(iter(params))])]
