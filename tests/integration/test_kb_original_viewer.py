"""Original-file access survives empty extraction and respects custody, policy and exact bytes.

Real PostgreSQL and ASGI own authorization/reference resolution. The storage
double owns only the external object-store boundary; no provider call is needed.
"""

import hashlib
from uuid import UUID, uuid4

from botocore.exceptions import ClientError
import pytest
import sqlalchemy as sa

from agentflow_core.app.endpoints import document_viewer
from agentflow_core.database.connection import get_async_session
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.source_files import read_source_file_page
from tests.fixtures.api_client import authenticated_client
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_kb_source_custody import _register, _source, _write
from tests.integration.test_kb_source_inventory import _set_access, _with_denials

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.fixture
def original_owner(processing_tenant):
    return authenticated_principal_fixture(user_id="auth0|original-owner", tenant_name=processing_tenant)


@pytest.fixture
def original_store(monkeypatch, processing_tenant):
    class OriginalStore:
        objects = {}
        calls = []
        error_code = None
        head_size = None

        async def get_file_metadata(self, key):
            self.calls.append(("HEAD", key))
            if self.error_code or key not in self.objects:
                raise ClientError({"Error": {"Code": self.error_code or "NoSuchKey"}}, "HeadObject")
            content = self.objects[key]
            return {"size": len(content) if self.head_size is None else self.head_size}

        async def download_file(self, key, *, return_content):
            assert return_content is True
            self.calls.append(("GET", key))
            return self.objects[key]

    instance = OriginalStore()

    def get_store(tenant):
        assert tenant == processing_tenant
        return instance

    monkeypatch.setattr(document_viewer, "get_s3_service", get_store)
    return instance


async def _request(principal, kb_id, document_id, *, route="download", **params):
    async with authenticated_client(principal) as client:
        return await client.get(
            f"/api/v1/documents/{route}",
            params={"source": "knowledge_base", "kb_id": kb_id, "document_id": document_id, **params},
        )


async def _admit(
    kb, database, original_store, *, content=b"%PDF-1.7\n\x00\xff", state="empty", filename="Quarterly résumé.pdf"
):
    source = _source(kb.id, "original", filename=filename).model_copy(
        update={"size_bytes": len(content), "checksum_sha256": hashlib.sha256(content).hexdigest()}
    )
    original_store.objects[source.object_key] = content
    version = (await _register(kb.id, [source]))[0]
    if state == "empty":
        await database.publish_empty_source(
            version=version, s3_key=source.object_key, source_file=source.source_file, file_hash=source.checksum_sha256
        )
    elif state == "indexed":
        await database.add_document_chunks(
            document_id=source.document_id,
            chunks=[Document(id="original-chunk", content="Searchable excerpt", metadata={})],
            embeddings=[[0.1] * 1536],
            file_hash=source.checksum_sha256,
            source_file=source.source_file,
            s3_key=source.object_key,
            source_version=version,
        )
    else:
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE kb_source_files SET state=:state WHERE kb_id=:kb_id"),
                {"state": state, "kb_id": UUID(kb.id)},
            )
            await session.commit()
    return source, version


@pytest.mark.parametrize("state", ["empty", "failed", "indexed"])
async def test_retained_native_original_is_viewable_without_chunks_or_index_initialization(
    source_kb, original_owner, original_store, monkeypatch, state
):
    """Empty/failed extraction cannot hide the original or turn PDF bytes into UTF-8 text."""
    from agentflow_core.knowledge.knowledge_base import KnowledgeBase

    kb, database = source_kb
    await _set_access(kb, original_owner)
    source, _version = await _admit(kb, database, original_store, state=state)

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("Original viewing must not initialize retrieval")

    monkeypatch.setattr(KnowledgeBase, "initialize", forbidden)
    before = (await read_source_file_page(kb_id=UUID(kb.id))).sources
    preview = await _request(original_owner, kb.id, source.document_id, route="viewer")
    assert preview.status_code == 200, preview.text
    payload = preview.json()
    assert (payload["filename"], payload["encoding"], payload["content"], payload["size"], payload["media_type"]) == (
        "Quarterly résumé.pdf",
        "binary",
        "",
        source.size_bytes,
        "application/pdf",
    )
    assert payload["viewer_locator"] == {"source": "knowledge_base", "kb_id": kb.id, "document_id": "original"}
    assert "last_modified" not in payload  # Registry/index changes do not establish the original file's timestamp.
    assert original_store.calls == []
    download = await _request(original_owner, kb.id, source.document_id)
    assert download.status_code == 200, download.text
    assert download.content == original_store.objects[source.object_key]
    assert download.headers["content-type"] == "application/pdf"
    assert download.headers["cache-control"] == "private, no-store"
    assert download.headers["x-content-type-options"] == "nosniff"
    assert "filename*=UTF-8''Quarterly%20r%C3%A9sum%C3%A9.pdf" in download.headers["content-disposition"]
    assert original_store.calls == [("HEAD", source.object_key), ("GET", source.object_key)]
    assert (await read_source_file_page(kb_id=UUID(kb.id))).sources == before


@pytest.mark.parametrize("denial", ["id", "qualified", "filename", "path", "kb", "foreign_kb", "path_conflict"])
async def test_original_policy_denial_or_wrong_locator_never_reaches_storage(
    source_kb, original_owner, original_store, denial
):
    """An exact source locator cannot bypass file aliases, KB policy, or the owning KB."""
    kb, database = source_kb
    await _set_access(kb, original_owner, scope_id="athens")
    source, _version = await _admit(kb, database, original_store)
    principal, target_kb, params = original_owner, kb.id, {}
    aliases = {
        "id": source.document_id,
        "qualified": f"{kb.id}/{source.document_id}",
        "filename": source.original_filename,
        "path": source.source_file,
    }
    if denial in aliases:
        principal = _with_denials(original_owner, [aliases[denial]])
    elif denial == "kb":
        principal = _with_denials(original_owner, [kb.id], resource_type="knowledge_base")
    elif denial == "foreign_kb":
        target_kb = str(uuid4())
    else:
        params = {"file_path": "different/file.pdf"}
    for route in ("viewer", "download") if denial != "path_conflict" else ("viewer",):
        response = await _request(principal, target_kb, source.document_id, route=route, **params)
        assert response.status_code == 404, response.text
    assert original_store.calls == []


async def test_removed_document_in_managed_kb_cannot_use_stale_chunks(source_kb, original_owner, original_store):
    """A tombstone or incomplete custody inventory must never resurrect an indexed original."""
    kb, database = source_kb
    await _set_access(kb, original_owner)
    source, _version = await _admit(kb, database, original_store, state="indexed")
    # Retain stale chunks deliberately: a tombstone must own reads even before cleanup.
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE kb_source_files SET state='removed' WHERE kb_id=:kb_id"), {"kb_id": UUID(kb.id)}
        )
        await session.execute(
            sa.text("UPDATE knowledge_bases SET published_at = now() WHERE id=:kb_id"), {"kb_id": UUID(kb.id)}
        )
        await session.commit()
    response = await _request(original_owner, kb.id, source.document_id)
    assert response.status_code == 404, response.text
    assert original_store.calls == []


@pytest.mark.parametrize("failure", ["missing", "outage", "size", "checksum", "head_vs_bytes", "oversize"])
async def test_original_download_distinguishes_integrity_from_storage_outage(
    source_kb, original_owner, original_store, failure
):
    """Missing/corrupt bytes cannot pass as the admitted original; transient outages remain retryable."""
    kb, database = source_kb
    await _set_access(kb, original_owner)
    source, _version = await _admit(kb, database, original_store)
    if failure == "missing":
        original_store.objects.clear()
    elif failure == "outage":
        original_store.error_code = "AccessDenied"
    elif failure == "size":
        original_store.objects[source.object_key] += b"extra"
    elif failure == "checksum":
        original_store.objects[source.object_key] = b"x" * source.size_bytes
    elif failure == "oversize":
        original_store.head_size = document_viewer.MAX_FILE_SIZE + 1
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE kb_source_files SET size_bytes=:size WHERE kb_id=:kb_id"),
                {"size": original_store.head_size, "kb_id": UUID(kb.id)},
            )
            await session.commit()
    else:
        original_store.objects[source.object_key] += b"extra"
        original_store.head_size = source.size_bytes
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE kb_source_files SET checksum_sha256=NULL WHERE kb_id=:kb_id"),
                {"kb_id": UUID(kb.id)},
            )
            await session.commit()
    response = await _request(original_owner, kb.id, source.document_id)
    if failure == "oversize":
        assert response.status_code == 413, response.text
        assert response.json() == {
            "request_id": response.headers["X-Request-ID"],
            "code": "kb_source_object_too_large",
            "message": "Original file exceeds the 100MB read limit.",
            "details": None,
            "detail": "Original file exceeds the 100MB read limit.",
        }
        assert original_store.calls == [("HEAD", source.object_key)]
        return
    assert response.status_code == (503 if failure == "outage" else 409), response.text
    assert response.json()["code"] == (
        "kb_source_store_unavailable" if failure == "outage" else "kb_source_object_unavailable"
    )
    if failure in {"missing", "outage", "size"}:
        assert original_store.calls == [("HEAD", source.object_key)]


@pytest.mark.parametrize("content", [b"", "Résumé\n\t  evidence ".encode(), b"\xff"])
async def test_text_original_preserves_empty_and_unicode_source_bytes(
    source_kb, original_owner, original_store, content
):
    """Zero-byte originals render successfully and Unicode content is never replaced with chunk text."""
    kb, database = source_kb
    await _set_access(kb, original_owner)
    source, _version = await _admit(kb, database, original_store, content=content, filename="Original notes.txt")
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE kb_source_files SET media_type='text/plain' WHERE kb_id=:kb_id"), {"kb_id": UUID(kb.id)}
        )
        await session.commit()
    response = await _request(original_owner, kb.id, source.document_id, route="viewer")
    if content == b"\xff":
        assert response.status_code == 422, response.text
        assert response.json() == {
            "request_id": response.headers["X-Request-ID"],
            "code": "document_not_utf8",
            "message": "Original file is not valid UTF-8 text. Download the original to view it.",
            "details": None,
            "detail": "Original file is not valid UTF-8 text. Download the original to view it.",
        }
        download = await _request(original_owner, kb.id, source.document_id)
        assert download.status_code == 200 and download.content == b"\xff"
        return
    assert response.status_code == 200, response.text
    assert (response.json()["content"], response.json()["encoding"], response.json()["size"]) == (
        content.decode(),
        "utf-8",
        len(content),
    )


@pytest.mark.parametrize("media_type", ["text/html", "application/xhtml+xml"])
async def test_unknown_original_name_stays_unknown_and_html_download_is_safe(
    source_kb, original_owner, original_store, media_type
):
    """Storage/staging identifiers cannot be presented as an original filename; HTML cannot render inline."""
    kb, database = source_kb
    await _set_access(kb, original_owner)
    source, _version = await _admit(kb, database, original_store, content=b"<script>alert(1)</script>", filename=None)
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE kb_source_files SET size_bytes=NULL WHERE kb_id=:kb_id"), {"kb_id": UUID(kb.id)}
        )
        await session.commit()
    preview = await _request(original_owner, kb.id, source.document_id, route="viewer")
    assert preview.status_code == 200, preview.text
    assert "size" not in preview.json() and "byte_size" not in preview.json()
    assert preview.json().get("filename") is None and preview.json().get("display_name") is None
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE kb_source_files SET media_type=:media_type WHERE kb_id=:kb_id"),
            {"kb_id": UUID(kb.id), "media_type": media_type},
        )
        await session.commit()
    response = await _request(original_owner, kb.id, source.document_id)
    assert response.status_code == 200, response.text
    assert response.headers["content-disposition"] == "attachment; filename=\"document\"; filename*=UTF-8''document"
    assert response.content == b"<script>alert(1)</script>"


async def test_legacy_original_is_readable_only_while_entire_kb_is_untracked(source_kb, original_owner, original_store):
    """Legacy chunks retain access before adoption; partial custody cannot fall back to untracked rows."""
    kb, database = source_kb
    await _set_access(kb, original_owner)
    legacy = _source(kb.id, "legacy", filename="Legacy report.pdf")
    await _write(database, legacy, None)
    original_store.objects[legacy.object_key] = b"%PDF legacy original"
    before = (await read_source_file_page(kb_id=UUID(kb.id))).sources
    response = await _request(original_owner, kb.id, legacy.document_id)
    assert response.status_code == 200, response.text
    assert response.content == b"%PDF legacy original"
    assert (await read_source_file_page(kb_id=UUID(kb.id))).sources == before == []
    await _register(kb.id, [_source(kb.id, "tracked")])
    original_store.calls.clear()
    response = await _request(original_owner, kb.id, legacy.document_id)
    assert response.status_code == 404, response.text
    assert original_store.calls == []


@pytest.mark.parametrize(
    ("public", "available", "caller", "status"),
    [
        (False, False, "owner", 200),
        (False, False, "admin", 200),
        (False, True, "reader", 404),
        (True, True, "reader", 200),
        (True, False, "reader", 404),
    ],
)
async def test_original_reader_authority_does_not_widen_paused_kb_access(
    source_kb, original_owner, original_store, processing_tenant, public, available, caller, status
):
    """Recovery can inspect paused originals within owner/admin authority, while public readers need availability."""
    kb, database = source_kb
    await _set_access(kb, original_owner, public=public, available=available)
    source, _version = await _admit(kb, database, original_store)
    principal = (
        original_owner
        if caller == "owner"
        else authenticated_principal_fixture(
            user_id="auth0|original-other",
            tenant_name=processing_tenant,
            token_scopes=("agentflow:admin",) if caller == "admin" else (),
        )
    )
    response = await _request(principal, kb.id, source.document_id)
    assert response.status_code == status, response.text
    if status == 200:
        assert response.content == original_store.objects[source.object_key]
    else:
        assert response.json()["code"] == "knowledge_base_not_found"
        assert original_store.calls == []


@pytest.mark.parametrize(
    ("field", "value"),
    [("kb_id", " padded "), ("kb_id", "Quarterly handbook"), ("document_id", " padded "), ("document_id", "")],
)
async def test_original_locator_rejects_missing_padded_or_named_values_before_storage(
    source_kb, original_owner, original_store, field, value
):
    """Viewer identifiers are exact: a KB is addressed by UUID only, and a padded locator is not repaired."""
    kb, database = source_kb
    await _set_access(kb, original_owner)
    source, _version = await _admit(kb, database, original_store)
    args = {"kb_id": kb.id, "document_id": source.document_id, field: value}
    response = await _request(original_owner, route="viewer", **args)
    assert response.status_code == 422, response.text
    if field == "kb_id":
        assert response.json()["code"] == "request_invalid"
        assert [error["loc"] for error in response.json()["details"]["errors"]] == [["query", "kb_id"]]
    else:
        assert response.json() == {
            "request_id": response.headers["X-Request-ID"],
            "code": "document_query_invalid",
            "message": f"{field} is required"
            if value == ""
            else f"{field} cannot include leading or trailing whitespace",
            "details": {"parameter": field},
            "detail": {
                "code": "document_query_invalid",
                "error_code": "document_query_invalid",
                "message": f"{field} is required"
                if value == ""
                else f"{field} cannot include leading or trailing whitespace",
                "parameter": field,
            },
        }
    assert original_store.calls == []
