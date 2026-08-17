"""Regression: ``replace_files`` / ``remove_files`` must clean up orphaned S3 objects.

The KB-level ``DELETE /knowledge-bases/{id}`` and per-document
``DELETE /documents/{document_id}`` paths both delete the source file from S3
alongside the PGVector chunk delete. ``replace_files`` and ``remove_files``
shrink ``source_paths`` and rebuild the vector DB but used to leave orphaned
S3 objects behind forever — this test pins the cleanup behavior.
"""

from __future__ import annotations

from typing import Any

import pytest

from framework.knowledge import knowledge_base as kb_module
from framework.knowledge.knowledge_base import KnowledgeBase

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeVectorDB:
    """Minimal vector DB stub: tracks list_documents/delete_document_chunks calls."""

    def __init__(self, documents: list[dict[str, Any]]):
        self._documents = list(documents)
        self.deleted_document_ids: list[str] = []

    async def list_documents(self) -> list[dict[str, Any]]:
        return [dict(doc) for doc in self._documents]

    async def delete_document_chunks(self, document_id: str) -> int:
        self.deleted_document_ids.append(document_id)
        # Drop matching docs so a follow-up list_documents reflects the change.
        before = len(self._documents)
        self._documents = [d for d in self._documents if d.get("document_id") != document_id]
        return before - len(self._documents)


class _FakeS3Service:
    def __init__(self):
        self.delete_calls: list[dict[str, Any]] = []

    async def delete_kb_files(self, kb_id: str, s3_keys: list[str] | None = None) -> int:
        self.delete_calls.append({"kb_id": kb_id, "s3_keys": list(s3_keys) if s3_keys else None})
        return len(s3_keys) if s3_keys else 0


def _make_kb(monkeypatch: pytest.MonkeyPatch, vector_db: _FakeVectorDB, s3_service: _FakeS3Service) -> KnowledgeBase:
    """Construct a KB with ``build_or_load`` simulated to return the doc IDs
    derived from the current ``source_paths`` (basename stem) — matching how
    the real KB indexes plain files."""
    import os as _os

    kb = KnowledgeBase.__new__(KnowledgeBase)
    kb._id = "kb-123"
    kb.vector_db_type = "pgvector"
    kb._vector_db = vector_db
    kb.source_paths = ["/uploads/keep.pdf", "/uploads/drop_one.pdf", "/uploads/drop_two.pdf"]
    kb._source = None
    kb._source_loaded = False
    # Default tests use non-DB-backed mode so save_to_database is skipped;
    # tests that pin the persist contract flip _db_backed and patch
    # save_to_database to a recording AsyncMock.
    kb._db_backed = False

    async def _fake_build_or_load(*, force_rebuild: bool = False) -> set[str]:  # noqa: ARG001
        # Mirror knowledge_base.build_or_load's plain-file document_id derivation:
        # ``os.path.splitext(os.path.basename(source_file))[0]``.
        return {_os.path.splitext(_os.path.basename(p))[0] for p in kb.source_paths if p}

    monkeypatch.setattr(kb, "build_or_load", _fake_build_or_load)
    monkeypatch.setattr(kb, "_create_source", lambda: None)

    # Tenant context resolves to a fixed tenant; s3 service factory returns our stub.
    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.get_current_tenant",
        lambda: "acme",
    )
    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.get_s3_service",
        lambda _tenant: s3_service,
    )
    return kb


@pytest.mark.asyncio
async def test_replace_files_persists_source_paths_for_db_backed_kb(monkeypatch: pytest.MonkeyPatch) -> None:
    """``replace_files`` must call ``save_to_database`` on a DB-backed KB so
    the new ``source_paths`` (and ``updated_at``) actually land in
    metadata storage. The JSON KB-update endpoint relies on the lifecycle
    method's internal save — without it, ``replace`` silently drops
    persistence even though the vector DB is updated.
    """
    from unittest.mock import AsyncMock

    vector_db = _FakeVectorDB(
        documents=[
            {"document_id": "keep", "source_file": "/uploads/keep.pdf", "s3_key": "knowledge_bases/kb-123/keep.pdf"},
        ]
    )
    s3 = _FakeS3Service()
    kb = _make_kb(monkeypatch, vector_db, s3)
    kb._db_backed = True
    save_mock = AsyncMock(return_value=kb._id)
    monkeypatch.setattr(kb, "save_to_database", save_mock)

    await kb.replace_files(["/uploads/keep.pdf", "/uploads/new.pdf"])

    save_mock.assert_awaited_once()
    assert kb.source_paths == ["/uploads/keep.pdf", "/uploads/new.pdf"]


@pytest.mark.asyncio
async def test_remove_files_persists_source_paths_for_db_backed_kb(monkeypatch: pytest.MonkeyPatch) -> None:
    """Symmetric to ``replace_files`` — ``remove_files`` must persist the
    shrunken ``source_paths`` so the metadata DB matches the vector DB.
    """
    from unittest.mock import AsyncMock

    vector_db = _FakeVectorDB(
        documents=[
            {"document_id": "keep", "source_file": "/uploads/keep.pdf", "s3_key": "knowledge_bases/kb-123/keep.pdf"},
            {
                "document_id": "drop_one",
                "source_file": "/uploads/drop_one.pdf",
                "s3_key": "knowledge_bases/kb-123/drop_one.pdf",
            },
        ]
    )
    s3 = _FakeS3Service()
    kb = _make_kb(monkeypatch, vector_db, s3)
    kb._db_backed = True
    save_mock = AsyncMock(return_value=kb._id)
    monkeypatch.setattr(kb, "save_to_database", save_mock)

    await kb.remove_files(["/uploads/drop_one.pdf"])

    save_mock.assert_awaited_once()
    assert kb.source_paths == ["/uploads/keep.pdf", "/uploads/drop_two.pdf"]


@pytest.mark.asyncio
async def test_replace_files_skips_save_when_not_db_backed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-DB-backed KBs (legacy / in-memory) must not attempt to persist
    — the ``_db_backed`` gate keeps them functional without a tenant DB.
    """
    from unittest.mock import AsyncMock

    vector_db = _FakeVectorDB(documents=[{"document_id": "keep", "source_file": "/uploads/keep.pdf", "s3_key": None}])
    s3 = _FakeS3Service()
    kb = _make_kb(monkeypatch, vector_db, s3)
    save_mock = AsyncMock()
    monkeypatch.setattr(kb, "save_to_database", save_mock)

    await kb.replace_files(["/uploads/keep.pdf"])

    save_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_replace_files_preserves_published_documents_when_rebuild_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    original_documents = [
        {
            "document_id": "published",
            "source_file": "/uploads/published.pdf",
            "s3_key": "knowledge_bases/kb-123/published.pdf",
        }
    ]
    vector_db = _FakeVectorDB(documents=original_documents)
    s3 = _FakeS3Service()
    kb = _make_kb(monkeypatch, vector_db, s3)
    original_paths = list(kb.source_paths)
    original_source = kb._source
    kb._source_loaded = True
    kb._db_backed = True
    save_mock = AsyncMock()
    monkeypatch.setattr(kb, "save_to_database", save_mock)
    monkeypatch.setattr(kb, "build_or_load", AsyncMock(return_value=set()))

    with pytest.raises(ValueError, match="produced no searchable documents"):
        await kb.replace_files(["/uploads/empty.pdf"])

    assert kb.source_paths == original_paths
    assert kb._source is original_source
    assert kb._source_loaded is True
    assert vector_db.deleted_document_ids == []
    assert await vector_db.list_documents() == original_documents
    assert s3.delete_calls == []
    save_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_replace_files_restores_previous_source_state_when_rebuild_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vector_db = _FakeVectorDB(documents=[])
    kb = _make_kb(monkeypatch, vector_db, _FakeS3Service())
    original_paths = list(kb.source_paths)
    original_source = object()
    kb._source = original_source
    kb._source_loaded = True

    async def _fail_rebuild(*, force_rebuild: bool = False) -> set[str]:
        assert force_rebuild is True
        raise RuntimeError("replacement indexing failed")

    monkeypatch.setattr(kb, "build_or_load", _fail_rebuild)

    with pytest.raises(RuntimeError, match="replacement indexing failed"):
        await kb.replace_files(["/uploads/replacement.pdf"])

    assert kb.source_paths == original_paths
    assert kb._source is original_source
    assert kb._source_loaded is True


@pytest.mark.asyncio
async def test_remove_files_restores_previous_source_state_when_rebuild_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mirror of the ``replace_files`` rollback: a failed shrink rebuild must
    not leave in-memory state claiming the files are gone while the vector DB
    still has them (and must not persist that claim)."""
    from unittest.mock import AsyncMock

    vector_db = _FakeVectorDB(
        documents=[
            {"document_id": "keep", "source_file": "/uploads/keep.pdf", "s3_key": "knowledge_bases/kb-123/keep.pdf"},
        ]
    )
    kb = _make_kb(monkeypatch, vector_db, _FakeS3Service())
    kb._db_backed = True
    save_mock = AsyncMock()
    monkeypatch.setattr(kb, "save_to_database", save_mock)
    original_paths = list(kb.source_paths)
    original_source = object()
    kb._source = original_source
    kb._source_loaded = True

    async def _fail_rebuild(*, force_rebuild: bool = False) -> set[str]:
        assert force_rebuild is True
        raise RuntimeError("shrink rebuild failed")

    monkeypatch.setattr(kb, "build_or_load", _fail_rebuild)

    with pytest.raises(RuntimeError, match="shrink rebuild failed"):
        await kb.remove_files(["/uploads/drop_one.pdf"])

    assert kb.source_paths == original_paths
    assert kb._source is original_source
    assert kb._source_loaded is True
    assert vector_db.deleted_document_ids == []
    save_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_remove_files_refuses_to_wipe_remaining_documents_when_rebuild_scans_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shrink rebuild that indexes nothing while source paths remain means the
    local scan found no source bytes (vanished upload staging, S3-key source
    paths). Proceeding would orphan-clean every remaining document and its S3
    source object — it must fail loudly and roll back instead."""
    from unittest.mock import AsyncMock

    original_documents = [
        {"document_id": "keep", "source_file": "/uploads/keep.pdf", "s3_key": "knowledge_bases/kb-123/keep.pdf"},
        {
            "document_id": "drop_one",
            "source_file": "/uploads/drop_one.pdf",
            "s3_key": "knowledge_bases/kb-123/drop_one.pdf",
        },
    ]
    vector_db = _FakeVectorDB(documents=original_documents)
    s3 = _FakeS3Service()
    kb = _make_kb(monkeypatch, vector_db, s3)
    kb._db_backed = True
    save_mock = AsyncMock()
    monkeypatch.setattr(kb, "save_to_database", save_mock)
    original_paths = list(kb.source_paths)
    monkeypatch.setattr(kb, "build_or_load", AsyncMock(return_value=set()))

    with pytest.raises(ValueError, match="produced no searchable documents"):
        await kb.remove_files(["/uploads/drop_one.pdf"])

    assert kb.source_paths == original_paths
    assert vector_db.deleted_document_ids == []
    assert await vector_db.list_documents() == original_documents
    assert s3.delete_calls == []
    save_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_replace_files_drops_orphan_chunks_and_s3_objects(monkeypatch: pytest.MonkeyPatch) -> None:
    vector_db = _FakeVectorDB(
        documents=[
            {"document_id": "keep", "source_file": "/uploads/keep.pdf", "s3_key": "knowledge_bases/kb-123/keep.pdf"},
            {
                "document_id": "drop_one",
                "source_file": "/uploads/drop_one.pdf",
                "s3_key": "knowledge_bases/kb-123/drop_one.pdf",
            },
            {
                "document_id": "drop_two",
                "source_file": "/uploads/drop_two.pdf",
                "s3_key": "knowledge_bases/kb-123/drop_two.pdf",
            },
        ]
    )
    s3 = _FakeS3Service()
    kb = _make_kb(monkeypatch, vector_db, s3)

    await kb.replace_files(["/uploads/keep.pdf", "/uploads/new.pdf"])

    # The new path's document_id ("new") doesn't appear in pre-snapshot, so only
    # drop_one / drop_two are orphaned. keep.pdf survives.
    assert sorted(vector_db.deleted_document_ids) == ["drop_one", "drop_two"]
    assert len(s3.delete_calls) == 1
    call = s3.delete_calls[0]
    assert call["kb_id"] == "kb-123"
    assert sorted(call["s3_keys"]) == [
        "knowledge_bases/kb-123/drop_one.pdf",
        "knowledge_bases/kb-123/drop_two.pdf",
    ]


@pytest.mark.asyncio
async def test_replace_files_preserves_s3_object_reused_by_reindexed_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared_s3_key = "knowledge_bases/kb-123/playbook.md"
    vector_db = _FakeVectorDB(
        documents=[
            {"document_id": "old-checkout-id", "source_file": "/old/playbook.md", "s3_key": shared_s3_key},
        ]
    )
    s3 = _FakeS3Service()
    kb = _make_kb(monkeypatch, vector_db, s3)

    async def _reindex_current_source(*, force_rebuild: bool = False) -> set[str]:  # noqa: ARG001
        vector_db._documents.append(
            {"document_id": "current-checkout-id", "source_file": "/new/playbook.md", "s3_key": shared_s3_key}
        )
        return {"current-checkout-id"}

    monkeypatch.setattr(kb, "build_or_load", _reindex_current_source)

    await kb.replace_files(["/new/playbook.md"])

    assert vector_db.deleted_document_ids == ["old-checkout-id"]
    assert s3.delete_calls == []


@pytest.mark.asyncio
async def test_remove_files_drops_orphan_chunks_and_s3_objects(monkeypatch: pytest.MonkeyPatch) -> None:
    vector_db = _FakeVectorDB(
        documents=[
            {"document_id": "keep", "source_file": "/uploads/keep.pdf", "s3_key": "knowledge_bases/kb-123/keep.pdf"},
            {
                "document_id": "drop_one",
                "source_file": "/uploads/drop_one.pdf",
                "s3_key": "knowledge_bases/kb-123/drop_one.pdf",
            },
        ]
    )
    s3 = _FakeS3Service()
    kb = _make_kb(monkeypatch, vector_db, s3)

    await kb.remove_files(["/uploads/drop_one.pdf"])

    assert vector_db.deleted_document_ids == ["drop_one"]
    assert len(s3.delete_calls) == 1
    assert s3.delete_calls[0]["kb_id"] == "kb-123"
    assert s3.delete_calls[0]["s3_keys"] == ["knowledge_bases/kb-123/drop_one.pdf"]


@pytest.mark.asyncio
async def test_replace_files_no_op_when_no_orphans(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the new paths cover every existing doc, nothing should be cleaned up."""
    vector_db = _FakeVectorDB(
        documents=[
            {"document_id": "keep", "source_file": "/uploads/keep.pdf", "s3_key": "knowledge_bases/kb-123/keep.pdf"},
        ]
    )
    s3 = _FakeS3Service()
    kb = _make_kb(monkeypatch, vector_db, s3)

    await kb.replace_files(["/uploads/keep.pdf", "/uploads/new.pdf"])

    assert vector_db.deleted_document_ids == []
    assert s3.delete_calls == []


@pytest.mark.asyncio
async def test_remove_files_skips_s3_when_orphan_has_no_s3_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A doc with no recorded s3_key still has its chunks dropped, but no S3
    call is made (defensive: s3_keys list filters None/empty entries)."""
    vector_db = _FakeVectorDB(
        documents=[
            {"document_id": "stray", "source_file": "/uploads/stray.pdf", "s3_key": None},
        ]
    )
    s3 = _FakeS3Service()
    kb = _make_kb(monkeypatch, vector_db, s3)
    kb.source_paths = ["/uploads/stray.pdf"]

    await kb.remove_files(["/uploads/stray.pdf"])

    assert vector_db.deleted_document_ids == ["stray"]
    assert s3.delete_calls == []


@pytest.mark.asyncio
async def test_replace_files_swallows_botocore_client_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``botocore.exceptions.ClientError`` from S3 (e.g. AccessDenied,
    NoSuchBucket) must not crash ``replace_files`` after the vector DB
    rebuild already succeeded. The cleanup is best-effort.

    ``ClientError`` inherits from ``Exception`` (via ``BotoCoreError``) and
    is *not* a subclass of ``ConnectionError``/``TimeoutError``/``OSError``,
    so the broad-except is the only thing that prevents propagation.
    """
    from botocore.exceptions import ClientError

    vector_db = _FakeVectorDB(
        documents=[
            {"document_id": "drop", "source_file": "/uploads/drop.pdf", "s3_key": "knowledge_bases/kb-123/drop.pdf"},
        ]
    )

    class _BadS3Service(_FakeS3Service):
        async def delete_kb_files(self, kb_id: str, s3_keys: list[str] | None = None) -> int:  # noqa: ARG002
            raise ClientError(
                error_response={"Error": {"Code": "AccessDenied", "Message": "forbidden"}},
                operation_name="DeleteObjects",
            )

    s3 = _BadS3Service()
    kb = _make_kb(monkeypatch, vector_db, s3)

    # Must not raise — orphan chunks were deleted, only the S3 step failed and was logged.
    await kb.replace_files(["/uploads/keep.pdf"])

    assert vector_db.deleted_document_ids == ["drop"]


@pytest.mark.asyncio
async def test_replace_files_skips_cleanup_for_non_pgvector_kb(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-PGVector backends don't expose ``list_documents``; orphan snapshot
    must short-circuit cleanly so the rebuild still runs."""
    vector_db = _FakeVectorDB(documents=[])
    s3 = _FakeS3Service()
    kb = _make_kb(monkeypatch, vector_db, s3)
    kb.vector_db_type = "other"

    await kb.replace_files(["/uploads/keep.pdf"])

    assert vector_db.deleted_document_ids == []
    assert s3.delete_calls == []


@pytest.mark.asyncio
async def test_replace_files_preserves_zip_extracted_documents(monkeypatch: pytest.MonkeyPatch) -> None:
    """A kept zip path must NOT cause its extracted documents to be flagged
    as orphans.

    The extracted documents' ``document_id`` is the extracted filename stem
    (e.g. ``report``), not the zip's basename (``archive``). Earlier path→id
    derivation built ``kept_doc_ids = {"archive"}`` and deleted every
    extracted doc immediately after ``build_or_load`` re-created them.
    """
    vector_db = _FakeVectorDB(
        documents=[
            # Pre-rebuild: zip's extracted contents already indexed.
            {"document_id": "report", "source_file": "report.pdf", "s3_key": "knowledge_bases/kb-123/report.pdf"},
            {"document_id": "appendix", "source_file": "appendix.pdf", "s3_key": "knowledge_bases/kb-123/appendix.pdf"},
            # An unrelated doc that should be cleaned up.
            {
                "document_id": "stale",
                "source_file": "/uploads/stale.pdf",
                "s3_key": "knowledge_bases/kb-123/stale.pdf",
            },
        ]
    )
    s3 = _FakeS3Service()
    kb = _make_kb(monkeypatch, vector_db, s3)

    # Replace the build_or_load fake with one that mirrors how a zip source
    # would behave: kept zip in source_paths re-indexes its extracted docs.
    async def _zip_build_or_load(*, force_rebuild: bool = False) -> set[str]:  # noqa: ARG001
        # Simulate the FileKnowledgeSource zip-extraction step: a kept zip
        # path produces document_ids derived from the extracted filenames,
        # not the zip's own basename.
        ids: set[str] = set()
        for path in kb.source_paths:
            if path.endswith(".zip"):
                ids.update({"report", "appendix"})
            else:
                import os as _os

                ids.add(_os.path.splitext(_os.path.basename(path))[0])
        return ids

    monkeypatch.setattr(kb, "build_or_load", _zip_build_or_load)

    # Keep the zip; drop the unrelated stale path.
    await kb.replace_files(["/uploads/archive.zip"])

    # Only the unrelated stale doc should be cleaned up — extracted docs survive.
    assert vector_db.deleted_document_ids == ["stale"]
    assert s3.delete_calls == [{"kb_id": "kb-123", "s3_keys": ["knowledge_bases/kb-123/stale.pdf"]}]


def test_module_imports_do_not_regress():
    """Pin the public callable surface this test exercises."""
    assert hasattr(kb_module, "KnowledgeBase")
    assert callable(KnowledgeBase.replace_files)
    assert callable(KnowledgeBase.remove_files)
