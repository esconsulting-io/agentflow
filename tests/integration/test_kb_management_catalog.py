"""Published empty KBs remain recoverable without exposing provisional or denied resources."""

from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.source_files import read_source_file_page
from agentflow_core.storage.s3_service import S3Service
from tests.fixtures.api_client import authenticated_client
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_kb_source_custody import _register, _source, _write
from tests.integration.test_kb_source_inventory import _set_access, _with_denials

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.fixture
def catalog_owner(processing_tenant, monkeypatch):
    async def forbid_initialization(*_args, **_kwargs):
        raise AssertionError("Catalog and metadata changes must not initialize an index")

    monkeypatch.setattr(KnowledgeBase, "initialize", forbid_initialization)
    monkeypatch.setattr(S3Service, "get_file_metadata", forbid_initialization)
    return authenticated_principal_fixture(user_id="auth0|catalog-owner", tenant_name=processing_tenant)


async def _request(principal, method, path="", **kwargs):
    async with authenticated_client(principal) as client:
        return await client.request(method, f"/api/v1/knowledge-bases{path}", **kwargs)


async def _publish_empty(kb, database):
    source = _source(kb.id, "empty")
    version = (await _register(kb.id, [source]))[0]
    await database.publish_empty_source(
        version=version, s3_key=source.object_key, source_file=source.source_file, file_hash=source.checksum_sha256
    )


@pytest.mark.parametrize(
    ("public", "available", "caller", "visible"),
    [
        (False, False, "owner", True),
        (False, False, "admin", True),
        (False, True, "other", False),
        (True, True, "other", True),
        (True, False, "other", False),
        (True, True, "denied", False),
        (True, True, "foreign_scope", False),
    ],
)
async def test_management_catalog_respects_empty_kb_owner_and_read_authority(
    source_kb, catalog_owner, processing_tenant, public, available, caller, visible
):
    """The owner/admin can recover an empty paused KB; public or signed access cannot widen ownership."""
    kb, database = source_kb
    scope_id = "athens" if caller == "denied" else "foreign" if caller == "foreign_scope" else None
    await _set_access(kb, catalog_owner, public=public, available=available, scope_id=scope_id)
    await _publish_empty(kb, database)
    principal = catalog_owner
    if caller in {"admin", "other"}:
        principal = authenticated_principal_fixture(
            user_id="auth0|catalog-other",
            tenant_name=processing_tenant,
            token_scopes=("agentflow:admin",) if caller == "admin" else (),
        )
    elif caller == "denied":
        principal = _with_denials(catalog_owner, [kb.id], resource_type="knowledge_base")
    before = (await read_source_file_page(kb_id=UUID(kb.id))).sources
    response = await _request(principal, "GET", params={"management_view": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["id"] for item in body] == ([kb.id] if visible else [])
    if visible:
        assert (body[0]["index_state"], body[0]["file_count"], body[0]["document_count"], body[0]["chunk_count"]) == (
            "empty",
            1,
            0,
            0,
        )
        assert body[0]["available"] is available
    detail = await _request(principal, "GET", f"/{kb.id}")
    assert detail.status_code == (200 if visible else 404), detail.text
    if visible:
        assert detail.json()["processing_stats"] == {
            "total_characters": 0,
            "total_words": 0,
            "avg_chunk_size": 0.0,
            "pdf_images_skipped": False,
        }
        assert detail.json()["index_state"] == "empty"
        assert "files" not in detail.json()
    else:
        assert detail.json()["code"] == "knowledge_base_not_found"
    runtime = await _request(principal, "GET")
    assert runtime.status_code == 200 and runtime.json() == []
    assert (await read_source_file_page(kb_id=UUID(kb.id))).sources == before


@pytest.mark.parametrize("source_count", [1, 128])
async def test_catalog_counts_retained_sources_after_file_policy_in_bounded_reads(
    source_kb, catalog_owner, source_count
):
    """Retained failed/empty originals count separately from chunks, without denied file counts or per-file I/O."""
    await _assert_retained_source_counts(source_kb, catalog_owner, source_count)


async def _assert_retained_source_counts(source_kb, catalog_owner, source_count):
    kb, database = source_kb
    await _set_access(kb, catalog_owner, scope_id="athens")
    sources = [_source(kb.id, f"doc-{index:04}") for index in range(source_count)]
    versions = await _register(kb.id, sources)
    await _write(database, sources[0], versions[0])
    hidden = [
        _source(kb.id, "hidden-id"),
        _source(kb.id, "hidden-name", filename="Hidden pricing.pdf"),
        _source(kb.id, "hidden-path").model_copy(update={"source_file": "hidden/path.pdf"}),
        _source(kb.id, "removed"),
    ]
    hidden_versions = await _register(kb.id, hidden)
    for source, version in zip(hidden, hidden_versions, strict=True):
        await _write(database, source, version)
    await database.retire_source(version=hidden_versions[-1])
    unnamed = _source(kb.id, "unnamed", filename=None)
    failed = _source(kb.id, "failed", filename="Unreadable chart.pptx")
    empty_version, _failed_version = await _register(kb.id, [unnamed, failed])
    await database.publish_empty_source(
        version=empty_version, s3_key=unnamed.object_key, source_file=unnamed.source_file, file_hash="a" * 64
    )
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE kb_source_files SET state='failed' WHERE kb_id=:id AND document_id='failed'"),
            {"id": UUID(kb.id)},
        )
        # A skipped image in a hidden source must not trigger a warning for this reader.
        await session.execute(
            sa.text(
                "UPDATE kb_documents SET chunk_metadata=jsonb_build_object('pdf_images_skipped', true) "
                "WHERE kb_id=:id AND document_id='hidden-id'"
            ),
            {"id": UUID(kb.id)},
        )
        await session.commit()
    principal = _with_denials(
        catalog_owner,
        [f"{kb.id}/hidden-id", "Hidden pricing.pdf", "hidden/path.pdf", f"{uuid4()}/{sources[0].document_id}"],
    )
    before = (await read_source_file_page(kb_id=UUID(kb.id), limit=1000)).sources
    db = await get_database()
    statements = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        response = await _request(principal, "GET", params={"management_view": True})
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert response.status_code == 200, response.text
    assert len(statements) == 2, statements
    row = response.json()[0]
    assert (row["file_count"], row["document_count"], row["chunk_count"], row["index_state"]) == (
        source_count + 2,
        1,
        1,
        "ready",
    )
    assert row["processing_status"] == ("failed" if source_count == 1 else "queued")
    statements.clear()
    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        detail = await _request(principal, "GET", f"/{kb.id}")
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert detail.status_code == 200, detail.text
    assert len(statements) == 3, statements
    assert detail.json()["processing_status"] == row["processing_status"]
    assert detail.json()["processing_stats"] == {
        "total_characters": len("Original searchable evidence"),
        "total_words": 3,
        "avg_chunk_size": float(len("Original searchable evidence")),
        "pdf_images_skipped": False,
    }
    assert "files" not in detail.json()
    assert (await read_source_file_page(kb_id=UUID(kb.id), limit=1000)).sources == before


async def test_catalog_projects_visible_sources_independently_of_global_job_state(source_kb, catalog_owner):
    """Visible-file state ignores denied/removed files and global job state without changing indexed counts."""
    kb, database = source_kb
    await _set_access(kb, catalog_owner, scope_id="athens")
    sources = [_source(kb.id, identity) for identity in ("original", "added", "hidden", "removed")]
    versions = await _register(kb.id, sources)
    for source, version in zip(sources, versions, strict=True):
        await _write(database, source, version)
    await database.retire_source(version=versions[-1])
    principal = _with_denials(catalog_owner, [f"{kb.id}/hidden"])
    from agentflow_core.knowledge.processing_status import write_processing_status

    async with get_async_session() as session:
        await write_processing_status(session, kb.id, "processing")
        await session.execute(
            sa.text("UPDATE kb_source_files SET state='failed' WHERE kb_id=:id AND document_id='hidden'"),
            {"id": UUID(kb.id)},
        )
        await session.commit()
    for state, expected in (
        ("indexed", "ready"),
        ("queued", "queued"),
        ("processing", "processing"),
        ("failed", "failed"),
        ("indexed", "ready"),
    ):
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE kb_source_files SET state=:state WHERE kb_id=:id AND document_id='added'"),
                {"id": UUID(kb.id), "state": state},
            )
            await session.commit()
        response = await _request(principal, "GET", params={"management_view": True})
        assert response.status_code == 200, response.text
        row = response.json()[0]
        assert row["processing_status"] == expected
        assert (row["file_count"], row["document_count"], row["chunk_count"], row["index_state"]) == (2, 2, 2, "ready")
        async with get_async_session() as session:
            persisted_status = await session.scalar(
                sa.text("SELECT config#>>'{source_config,processing_status}' FROM knowledge_bases WHERE id=:id"),
                {"id": UUID(kb.id)},
            )
        assert persisted_status == "processing"


async def test_catalog_filters_signed_kb_decisions_before_pagination_and_preserves_id_precedence(
    source_kb, catalog_owner, processing_tenant
):
    """A denied newest KB cannot empty a page; an explicit ID decision still wins over a name decision."""
    kb, _database = source_kb
    await _set_access(kb, catalog_owner, scope_id="athens")
    denied = make_knowledge_base(
        name=f"hidden-{uuid4()}", description="Hidden catalog fixture", tenant=processing_tenant
    )
    await denied.save_to_database()
    try:
        await _set_access(denied, catalog_owner, scope_id="athens")
        principal = _with_denials(catalog_owner, [denied.id], resource_type="knowledge_base")
        response = await _request(principal, "GET", params={"management_view": True, "limit": 1})
        assert response.status_code == 200, response.text
        assert [row["id"] for row in response.json()] == [kb.id]
        decisions = principal.runtime_context["effectiveConfigDetail"]["resourceDecisions"]
        principal = principal.model_copy(
            update={
                "runtime_context": {
                    "effectiveConfigDetail": {
                        "resourceDecisions": [
                            {**decisions[0], "resource_id": kb.name},
                            {**decisions[0], "resource_id": kb.id, "binding_action": "add", "enabled": True},
                            decisions[0],
                        ]
                    }
                }
            }
        )
        response = await _request(principal, "GET", params={"management_view": True, "limit": 1})
        assert response.status_code == 200, response.text
        assert [row["id"] for row in response.json()] == [kb.id]
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id=:id"), {"id": UUID(denied.id)})
            await session.commit()


async def test_empty_metadata_and_availability_updates_preserve_index_state(
    source_kb, catalog_owner, processing_tenant, monkeypatch
):
    """Editing or pausing an empty KB cannot reactivate search or rewrite its retained source generations."""
    from agentflow_core.app.endpoints.knowledge_bases import update as update_endpoint

    kb, database = source_kb
    await _set_access(kb, catalog_owner, public=True)
    await _publish_empty(kb, database)
    before = (await read_source_file_page(kb_id=UUID(kb.id))).sources
    update = await _request(catalog_owner, "PATCH", f"/{kb.id}", json={"description": "Updated empty source guidance"})
    assert update.status_code == 200, update.text
    assert update.json()["description"] == "Updated empty source guidance"
    assert update.json()["editable"] is True
    reader = authenticated_principal_fixture(user_id="auth0|catalog-reader", tenant_name=processing_tenant)
    read_only = await _request(reader, "PATCH", f"/{kb.id}", json={"description": "Unauthorized public edit"})
    assert read_only.status_code == 404, read_only.text
    assert read_only.json()["code"] == "knowledge_base_not_found"
    forbidden = await _request(catalog_owner, "PATCH", f"/{kb.id}", json={"available": False})
    assert forbidden.status_code == 403, forbidden.text
    assert forbidden.json()["code"] == "permission_denied"
    admin = authenticated_principal_fixture(
        user_id="auth0|catalog-admin", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )

    async def invalidate(**_kwargs):
        return None

    monkeypatch.setattr(update_endpoint, "invalidate_tenant_runtime_caches", invalidate)
    for available in (False, False, True):
        response = await _request(admin, "PATCH", f"/{kb.id}", json={"available": available})
        assert response.status_code == 200, response.text
        assert (response.json()["id"], response.json()["available"]) == (kb.id, available)
        async with get_async_session() as session:
            row = (
                await session.execute(
                    sa.text(
                        "SELECT (published_at IS NOT NULL AND archived_at IS NULL) AS is_active, "
                        "source_index_empty, available, description FROM knowledge_bases WHERE id=:id"
                    ),
                    {"id": UUID(kb.id)},
                )
            ).one()
        assert tuple(row) == (False, True, available, "Updated empty source guidance")
    assert (await read_source_file_page(kb_id=UUID(kb.id))).sources == before


async def test_provisional_kb_is_absent_from_management_reads_and_mutations(source_kb, catalog_owner):
    """An unfinished creation cannot become editable, visible, or available through the management exception."""
    kb, _database = source_kb
    await _set_access(kb, catalog_owner)
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE knowledge_bases SET published_at = NULL WHERE id=:id"), {"id": UUID(kb.id)}
        )
        await session.commit()
    catalog = await _request(catalog_owner, "GET", params={"management_view": True})
    assert catalog.status_code == 200 and catalog.json() == []
    detail = await _request(catalog_owner, "GET", f"/{kb.id}")
    assert detail.status_code == 404, detail.text
    update = await _request(catalog_owner, "PATCH", f"/{kb.id}", json={"description": "Must not publish"})
    assert update.status_code == 404, update.text
    assert update.json()["code"] == "knowledge_base_not_found"
    db = await get_database()
    assert await ContentCatalogStore(db).set_db_knowledge_base_available(kb.id, True) is None


@pytest.mark.parametrize("literal", ["%", "_", "\\"])
async def test_catalog_search_matches_literal_text_and_pages_by_cursor(
    source_kb, catalog_owner, processing_tenant, literal
):
    """Search punctuation cannot match a different KB; the last page carries no cursor and offsets are rejected."""
    kb, _database = source_kb
    needle = f"Supplier{literal}renewal"
    decoy = make_knowledge_base(
        name=f"SupplierXrenewal-{uuid4()}", description="Catalog search fixture", tenant=processing_tenant
    )
    await decoy.save_to_database()
    try:
        await _set_access(kb, catalog_owner)
        await _set_access(decoy, catalog_owner)
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE knowledge_bases SET name=:name WHERE id=:id"), {"name": needle, "id": UUID(kb.id)}
            )
            await session.commit()
        first = await _request(catalog_owner, "GET", params={"search": needle, "limit": 1})
        assert first.status_code == 200, first.text
        assert [(row["id"], row["name"]) for row in first.json()] == [(kb.id, needle)]
        assert "x-next-cursor" not in first.headers
        skipped = await _request(catalog_owner, "GET", params={"search": needle, "limit": 1, "offset": 1})
        assert skipped.status_code == 422, skipped.text
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id=:id"), {"id": UUID(decoy.id)})
            await session.commit()
