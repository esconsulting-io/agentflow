"""File updates traverse HTTP admission, retained custody and atomic PostgreSQL publication.

Only object storage and embeddings are doubled. A failed/empty replacement
must retain the incumbent; retries read the admitted bytes, never a re-upload.
"""

import hashlib
import json
from pathlib import Path
from uuid import UUID

from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.asgi import app
from app.middleware.auth0_middleware import get_current_user
from framework.batch.job_store import get_status
from framework.batch.processor import process_kb_ingest_job
from framework.database.connection import get_async_session
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from framework.knowledge.source_files import read_source_file_page
from framework.services.s3_service import build_s3_key
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.vector_store import document_chunks
from tests.integration.test_kb_source_custody import _register, _source, _write
from tests.integration.test_kb_source_inventory import _set_access, _with_denials

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.fixture
def update_world(processing_tenant, monkeypatch, tmp_path):
    class Store:
        def __init__(self):
            self.objects = {}
            self.downloads = []
            self.deletions = []
            self.fail_embeddings = False

        async def upload_kb_file(self, kb_id, local_file_path, *, original_filename=None, expected_kb_created_at=None):
            key = build_s3_key("knowledge_bases", kb_id, Path(local_file_path).name)
            self.objects[key] = Path(local_file_path).read_bytes()
            return key

        async def download_kb_file(self, key):
            self.downloads.append(key)
            path = tmp_path / f"download-{len(self.downloads)}.txt"
            path.write_bytes(self.objects[key])
            return str(path)

        async def purge_kb_object_keys(self, kb_id, object_keys):
            await self.delete_kb_files(kb_id=kb_id, s3_keys=object_keys)

        async def delete_kb_files(self, *, kb_id, s3_keys):
            self.deletions.extend(s3_keys)
            for key in s3_keys:
                self.objects.pop(key, None)
            return len(s3_keys)

    store = Store()
    monkeypatch.chdir(tmp_path)
    for module in (
        "app.endpoints.knowledge_bases.documents",
        "framework.services.s3_service",
        "framework.knowledge.knowledge_base",
        "framework.knowledge.refresh",
        "framework.knowledge.kb_object_purge",
    ):
        monkeypatch.setattr(module + ".get_s3_service", lambda _tenant: store)

    async def embed(_self, contents, batch_size=256):
        if store.fail_embeddings:
            raise RuntimeError("Provider unavailable")
        return [[0.1] * 1536 for _ in contents]

    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", embed)
    owner = authenticated_principal_fixture(user_id="auth0|update-owner", tenant_name=processing_tenant)
    return owner, store


async def _request(owner, method, path, **kwargs):
    async def user():
        return owner

    app.dependency_overrides[get_current_user] = user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.request(method, "/api/v1" + path, **kwargs)
    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def _incumbent(kb, database, owner):
    await _set_access(kb, owner)
    source = _source(kb.id, "incumbent", filename="Current policy.txt")
    version = (await _register(kb.id, [source]))[0]
    await _write(database, source, version)
    return source, version


async def _chunks(kb):
    async with get_async_session() as session:
        return (
            await session.execute(
                sa.text("SELECT document_id, content FROM kb_documents WHERE kb_id=:id ORDER BY document_id"),
                {"id": UUID(kb.id)},
            )
        ).all()


@pytest.mark.parametrize("outcome", ["readable", "empty", "provider_failure", "removed_target"])
async def test_replacement_publishes_or_preserves_incumbent_and_retry_reads_retained_bytes(
    source_kb,
    processing_tenant,
    update_world,
    outcome,
):
    kb, database = source_kb
    owner, store = update_world
    original, target = await _incumbent(kb, database, owner)
    content = b"Replacement supplier policy requires quarterly evidence review." if outcome != "empty" else b""
    response = await _request(
        owner,
        "POST",
        f"/knowledge-bases/{kb.id}/documents",
        files=[("files", ("New policy.txt", content, "text/plain"))],
        data={"replacement": json.dumps(target.model_dump(mode="json"))},
    )
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    rows = (await read_source_file_page(kb_id=UUID(kb.id))).sources
    candidate = next(row for row in rows if row.document_id != original.document_id)
    assert (candidate.original_filename, candidate.size_bytes, candidate.checksum_sha256) == (
        "New policy.txt",
        len(content),
        hashlib.sha256(content).hexdigest(),
    )
    assert (candidate.replaces_document_id, candidate.replaces_generation) == (target.document_id, target.generation)
    assert await _chunks(kb) == [(original.document_id, "Original searchable evidence")]
    if outcome == "removed_target":
        await database.retire_source(version=target)
    store.fail_embeddings = outcome == "provider_failure"
    await process_kb_ingest_job(job_id, {"kb_id": kb.id}, processing_tenant)
    rows = (await read_source_file_page(kb_id=UUID(kb.id))).sources
    candidate = next(row for row in rows if row.document_id == candidate.document_id)
    if outcome == "readable":
        assert [(row.document_id, row.state) for row in rows] == [(candidate.document_id, "indexed")]
        assert await _chunks(kb) == [(candidate.document_id, content.decode())]
        assert candidate.replaces_document_id is None
    elif outcome == "empty":
        assert candidate.state == "empty" and candidate.chunk_count == 0
        assert await _chunks(kb) == [(original.document_id, "Original searchable evidence")]
    elif outcome == "removed_target":
        assert candidate.state == "failed" and await _chunks(kb) == []
    else:
        assert candidate.state == "failed"
        assert await _chunks(kb) == [(original.document_id, "Original searchable evidence")]
        before_objects = dict(store.objects)
        store.fail_embeddings = False
        retry = await _request(
            owner,
            "POST",
            f"/knowledge-bases/{kb.id}/sources/retry",
            json={
                "sources": [{"document_id": candidate.document_id, "generation": str(candidate.generation)}],
            },
        )
        assert retry.status_code == 202, retry.text
        await process_kb_ingest_job(retry.json()["job_id"], {"kb_id": kb.id}, processing_tenant)
        assert await _chunks(kb) == [(candidate.document_id, content.decode())]
        assert store.objects == before_objects
        assert store.downloads == [candidate.object_key, candidate.object_key]
    assert candidate.object_key in store.objects
    assert not list(Path("uploads").rglob("*.txt"))
    assert (await get_status(job_id))["status"] == (
        "failed" if outcome in {"provider_failure", "removed_target"} else "completed"
    )


@pytest.mark.parametrize("denial", ["stale", "id", "name", "private"])
async def test_rejected_replace_or_remove_keeps_original_and_compensates_only_new_upload(
    source_kb,
    update_world,
    denial,
):
    kb, database = source_kb
    owner, store = update_world
    original, target = await _incumbent(kb, database, owner)
    if denial == "stale":
        from uuid import uuid4

        target = target.model_copy(update={"generation": uuid4()})
    elif denial == "private":
        await _set_access(kb, owner, public=False)
        owner = authenticated_principal_fixture(user_id="auth0|outsider", tenant_name=owner.tenant_name)
    else:
        await _set_access(kb, owner, scope_id="athens")
        owner = _with_denials(
            owner, [f"{kb.id}/{original.document_id}" if denial == "id" else original.original_filename]
        )
    response = await _request(
        owner,
        "POST",
        f"/knowledge-bases/{kb.id}/documents",
        files=[("files", ("Rejected.txt", b"Unaccepted evidence", "text/plain"))],
        data={"replacement": json.dumps(target.model_dump(mode="json"))},
    )
    assert response.status_code == (404 if denial == "private" else 409), response.text
    if denial != "private":
        assert response.json()["code"] == "source_upload_conflict"
    assert store.objects == {}
    assert [(row.document_id, row.state) for row in (await read_source_file_page(kb_id=UUID(kb.id))).sources] == [
        (original.document_id, "indexed"),
    ]
    removed = await _request(
        owner,
        "DELETE",
        f"/knowledge-bases/{kb.id}/sources/{original.document_id}",
        params={"generation": str(target.generation)},
    )
    assert removed.status_code == (404 if denial == "private" else 409), removed.text
    if denial != "private":
        assert removed.json()["code"] == "source_removal_conflict"
    assert await _chunks(kb) == [(original.document_id, "Original searchable evidence")]


async def test_remove_empty_source_invalidates_exact_generation_and_does_not_remove_peer(source_kb, update_world):
    kb, database = source_kb
    owner, store = update_world
    original, _target = await _incumbent(kb, database, owner)
    response = await _request(
        owner,
        "POST",
        f"/knowledge-bases/{kb.id}/documents",
        files=[("files", ("Empty.txt", b"", "text/plain"))],
    )
    assert response.status_code == 202, response.text
    candidate = next(
        row
        for row in (await read_source_file_page(kb_id=UUID(kb.id))).sources
        if row.document_id != original.document_id
    )
    response = await _request(
        owner,
        "DELETE",
        f"/knowledge-bases/{kb.id}/sources/{candidate.document_id}",
        params={"generation": str(candidate.generation)},
    )
    assert response.status_code == 204, response.text
    from framework.database.migration_models import KnowledgeBaseObjectDeletion
    from framework.knowledge.kb_object_purge import process_kb_object_purge_job

    deletion_id = UUID(response.headers["X-KB-Object-Deletion-Id"])
    async with get_async_session() as session:
        receipt = await session.get(KnowledgeBaseObjectDeletion, deletion_id)
        assert receipt is not None and receipt.completed_at is None
        assert receipt.object_keys == [candidate.object_key]
    assert candidate.object_key in store.objects
    await process_kb_object_purge_job(
        job_id=receipt.job_id,
        request_payload={"deletion_id": str(deletion_id)},
        tenant_id=owner.tenant_name,
    )
    assert candidate.object_key not in store.objects
    assert await _chunks(kb) == [(original.document_id, "Original searchable evidence")]
    repeated = await _request(
        owner,
        "DELETE",
        f"/knowledge-bases/{kb.id}/sources/{candidate.document_id}",
        params={"generation": str(candidate.generation)},
    )
    assert repeated.status_code == 409


async def test_untracked_file_kb_stays_searchable_and_file_changes_name_recreation(source_kb, update_world):
    """A file KB indexed before file tracking keeps its chunks; each file change tells the user to recreate it."""
    kb, database = source_kb
    owner, store = update_world
    await _set_access(kb, owner)
    legacy = _source(kb.id, "legacy")
    await _write(database, legacy, None)
    recreate = "Recreate the knowledge base to change its files."

    upload = await _request(
        owner,
        "POST",
        f"/knowledge-bases/{kb.id}/documents",
        files=[("files", ("Addition.txt", b"New evidence", "text/plain"))],
    )
    assert upload.status_code == 409, upload.text
    assert upload.json() == {
        "request_id": upload.headers["X-Request-ID"],
        "code": "source_upload_conflict",
        "message": f"This knowledge base has files added before file tracking. {recreate}",
        "details": None,
        "detail": f"This knowledge base has files added before file tracking. {recreate}",
    }
    reindex = await _request(owner, "POST", f"/knowledge-bases/{kb.id}/reindex")
    assert reindex.status_code == 409, reindex.text
    assert reindex.json()["code"] == "reindex_conflict"
    assert reindex.json()["message"] == (
        "This knowledge base has no tracked files to rebuild. A knowledge base with files added before "
        "file tracking must be recreated to change its files."
    )
    inventory = await _request(owner, "GET", f"/knowledge-bases/{kb.id}/sources")
    assert inventory.status_code == 409, inventory.text
    assert inventory.json()["code"] == "source_inventory_untracked"
    assert inventory.json()["message"].endswith("recreate the knowledge base to change its files.")

    assert store.objects == {} and len(store.deletions) == 1
    assert (await read_source_file_page(kb_id=UUID(kb.id))).sources == []
    assert await _chunks(kb) == [(legacy.document_id, "Original searchable evidence")]
    assert (await document_chunks(database.kb_id, legacy.document_id))[0].content == "Original searchable evidence"


async def test_lost_admission_acknowledgement_never_deletes_accepted_originals(
    source_kb,
    update_world,
    monkeypatch,
):
    from app.endpoints.knowledge_bases import documents

    kb, database = source_kb
    owner, store = update_world
    await _incumbent(kb, database, owner)
    submit = documents.submit_uploaded_source_job

    async def commit_without_acknowledgement(**kwargs):
        await submit(**kwargs)
        raise ConnectionError("Commit acknowledgement lost")

    monkeypatch.setattr(documents, "submit_uploaded_source_job", commit_without_acknowledgement)
    with pytest.raises(ConnectionError, match="acknowledgement lost"):
        await _request(
            owner,
            "POST",
            f"/knowledge-bases/{kb.id}/documents",
            files=[("files", ("Retained.txt", b"Accepted original", "text/plain"))],
        )
    accepted = next(
        row for row in (await read_source_file_page(kb_id=UUID(kb.id))).sources if row.document_id != "incumbent"
    )
    assert store.objects[accepted.object_key] == b"Accepted original"
    assert store.deletions == []
    assert not list(Path("uploads").rglob("*.txt"))
    inventory = await _request(owner, "GET", f"/knowledge-bases/{kb.id}/sources")
    assert inventory.status_code == 200, inventory.text
    assert inventory.json()["processing_count"] == 1
    # A retry by another browser cannot dispatch a duplicate operation while
    # the accepted original is waiting for its real worker.
    monkeypatch.setattr(documents, "submit_uploaded_source_job", submit)
    duplicate = await _request(
        owner,
        "POST",
        f"/knowledge-bases/{kb.id}/documents",
        files=[("files", ("Duplicate.txt", b"Duplicate original", "text/plain"))],
    )
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["code"] == "source_upload_conflict"
    assert store.objects == {accepted.object_key: b"Accepted original"}
    assert len(store.deletions) == 1 and store.deletions[0] != accepted.object_key
    assert [(row.document_id, row.state) for row in (await read_source_file_page(kb_id=UUID(kb.id))).sources] == [
        (accepted.document_id, "queued"),
        ("incumbent", "indexed"),
    ]
