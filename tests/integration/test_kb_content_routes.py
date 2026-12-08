"""KB content routes answer with typed models, stored metadata and the standard ``ApiError`` body.

Real PostgreSQL and ASGI own authorization, catalog reads and chunk storage; no object-store or provider call is made.
"""

from uuid import UUID

from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.asgi import app
from app.middleware.auth0_middleware import get_current_user
from config.settings import DEFAULT_EMBEDDING_MODEL
from framework.database.connection import get_async_session
from framework.knowledge.base import Document
from framework.services.s3_service import S3Service
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.integration.test_kb_source_custody import _register, _source
from tests.integration.test_kb_source_inventory import _set_access

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.fixture
def owner(processing_tenant, monkeypatch):
    async def forbid_object_store(*_args, **_kwargs):
        raise AssertionError("KB content routes must not read the object store")

    monkeypatch.setattr(S3Service, "get_file_metadata", forbid_object_store)
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={DEFAULT_EMBEDDING_MODEL}))
    return authenticated_principal_fixture(user_id="auth0|content-owner", tenant_name=processing_tenant)


async def _get(principal, path):
    async def authenticated_user():
        return principal

    app.dependency_overrides[get_current_user] = authenticated_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.get(f"/api/v1/knowledge-bases{path}")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def _index(database, kb_id, *, file_size):
    await database.add_document_chunks(
        document_id="doc-1",
        chunks=[Document(id="doc-1-chunk", content="Supplier recovery plan", metadata={"file_size": file_size})],
        embeddings=[[0.1] * 1536],
        file_hash="a" * 64,
        s3_key=f"knowledge_bases/{kb_id}/doc-1.pdf",
        source_file="original/Recovery plan.pdf",
    )


async def test_chunk_lookup_returns_the_chunk_or_a_standard_404(source_kb, owner):
    """Fails when a missing chunk is reported as a 200 or the found chunk keeps a status discriminator."""
    kb, database = source_kb
    await _set_access(kb, owner)
    await _index(database, kb.id, file_size=4096)
    async with get_async_session() as session:
        chunk_id = await session.scalar(sa.text("SELECT id FROM kb_documents WHERE kb_id = :kb"), {"kb": UUID(kb.id)})

    found = await _get(owner, f"/{kb.id}/chunks/{chunk_id}")
    missing = await _get(owner, f"/{kb.id}/chunks/doc-1-missing")

    assert found.status_code == 200, found.text
    assert (found.json()["chunk_id"], found.json()["kb_id"], found.json()["content"]) == (
        chunk_id,
        kb.id,
        "Supplier recovery plan",
    )
    assert "status" not in found.json()
    assert missing.status_code == 404, missing.text
    assert missing.json() == {
        "request_id": missing.headers["X-Request-ID"],
        "code": "knowledge_base_chunk_not_found",
        "message": f"Chunk 'doc-1-missing' not found in knowledge base '{kb.id}'.",
        "details": {"knowledge_base_id": kb.id, "chunk_id": "doc-1-missing"},
        "detail": {
            "code": "knowledge_base_chunk_not_found",
            "error_code": "knowledge_base_chunk_not_found",
            "message": f"Chunk 'doc-1-missing' not found in knowledge base '{kb.id}'.",
            "knowledge_base_id": kb.id,
            "chunk_id": "doc-1-missing",
        },
    }


async def test_file_listing_reports_the_size_recorded_at_ingestion(source_kb, owner):
    """Fails when the file listing reads object-store metadata or drops the size recorded with the chunks."""
    kb, database = source_kb
    await _set_access(kb, owner)
    await _index(database, kb.id, file_size=4096)

    response = await _get(owner, f"/{kb.id}/files")

    assert response.status_code == 200, response.text
    (listed,) = response.json()
    assert (listed["document_id"], listed["filename"], listed["size_bytes"]) == ("doc-1", "Recovery plan.pdf", 4096)
    assert "s3_status" not in listed


async def test_detail_lists_retained_originals_without_readable_content(source_kb, owner):
    """Fails when the detail omits empty originals or still carries the constant capabilities block."""
    kb, database = source_kb
    await _set_access(kb, owner)
    readable, empty = _source(kb.id, "readable", filename="Plan.pdf"), _source(kb.id, "empty", filename="Scan.pdf")
    _readable_version, empty_version = await _register(kb.id, [readable, empty])
    await database.publish_empty_source(
        version=empty_version, s3_key=empty.object_key, source_file=empty.source_file, file_hash=empty.checksum_sha256
    )

    response = await _get(owner, f"/{kb.id}")

    assert response.status_code == 200, response.text
    assert response.json()["files_without_readable_content"] == ["Scan.pdf"]
    assert "capabilities" not in response.json()
