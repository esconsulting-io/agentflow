"""Source-path publication must follow successful rebuild and atomic cleanup admission.

Real PostgreSQL cleanup receipts, SDK failure/retry and object-reference preservation
are qualified in test_kb_object_purge; this file retains source-state failure contracts.
"""

from __future__ import annotations

from typing import Any

import pytest

from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from tests.fixtures.knowledge_bases import make_knowledge_base


class _FakeVectorDB:
    """Minimal vector DB stub: tracks list_documents/delete_document_chunks calls."""

    def __init__(self, documents: list[dict[str, Any]]):
        self._documents = list(documents)
        self.deleted_document_ids: list[str] = []

    async def list_documents(self) -> list[dict[str, Any]]:
        return [dict(doc) for doc in self._documents]

    async def delete_document_chunks_many(self, document_ids: list[str]) -> int:
        self.deleted_document_ids.extend(document_ids)
        before = len(self._documents)
        self._documents = [d for d in self._documents if d.get("document_id") not in document_ids]
        return before - len(self._documents)


_KB_ID = "00000000-0000-4000-8000-000000000123"


def _make_kb(monkeypatch: pytest.MonkeyPatch, vector_db: _FakeVectorDB) -> KnowledgeBase:
    """Construct a KB with ``build_or_load`` simulated to return the doc IDs
    derived from the current ``source_paths`` (basename stem) — matching how
    the real KB indexes plain files."""
    import os as _os

    kb = make_knowledge_base(
        tenant="acme",
        kb_id=_KB_ID,
        source_paths=["/uploads/keep.pdf", "/uploads/drop_one.pdf", "/uploads/drop_two.pdf"],
    )
    kb._vector_db = vector_db
    # Default tests use non-DB-backed mode so source-path persistence is skipped;
    # tests that pin the persist contract flip _db_backed and patch
    # _write_source_paths to a recording AsyncMock.

    async def _fake_build_or_load(*, force_rebuild: bool = False) -> set[str]:  # noqa: ARG001
        # Mirror knowledge_base.build_or_load's plain-file document_id derivation:
        # ``os.path.splitext(os.path.basename(source_file))[0]``.
        return {_os.path.splitext(_os.path.basename(p))[0] for p in kb.source_paths if p}

    monkeypatch.setattr(kb, "build_or_load", _fake_build_or_load)
    monkeypatch.setattr(kb, "_create_source", lambda: None)

    return kb


async def test_replace_files_persists_source_paths_for_db_backed_kb(monkeypatch: pytest.MonkeyPatch) -> None:
    """``replace_files`` must persist its source paths on a DB-backed KB so
    the new ``source_paths`` (and ``updated_at``) actually land in
    metadata storage. The JSON KB-update endpoint relies on the lifecycle
    method's internal save — without it, ``replace`` silently drops
    persistence even though the vector DB is updated.
    """
    from unittest.mock import AsyncMock

    vector_db = _FakeVectorDB(
        documents=[
            {"document_id": "keep", "source_file": "/uploads/keep.pdf", "s3_key": f"knowledge_bases/{_KB_ID}/keep.pdf"},
        ]
    )
    kb = _make_kb(monkeypatch, vector_db)
    kb._db_backed = True
    save_mock = AsyncMock(return_value=kb._id)
    monkeypatch.setattr(kb, "_write_source_paths", save_mock)

    await kb.replace_files(["/uploads/keep.pdf", "/uploads/new.pdf"])

    save_mock.assert_awaited_once()
    assert kb.source_paths == ["/uploads/keep.pdf", "/uploads/new.pdf"]


async def test_replace_files_skips_save_when_not_db_backed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-DB-backed KBs (legacy / in-memory) must not attempt to persist
    — the ``_db_backed`` gate keeps them functional without a tenant DB.
    """
    from unittest.mock import AsyncMock

    vector_db = _FakeVectorDB(documents=[{"document_id": "keep", "source_file": "/uploads/keep.pdf", "s3_key": None}])
    kb = _make_kb(monkeypatch, vector_db)
    save_mock = AsyncMock()
    monkeypatch.setattr(kb, "_write_source_paths", save_mock)

    await kb.replace_files(["/uploads/keep.pdf"])

    save_mock.assert_not_awaited()


async def test_replace_files_preserves_published_documents_when_rebuild_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    original_documents = [
        {
            "document_id": "published",
            "source_file": "/uploads/published.pdf",
            "s3_key": f"knowledge_bases/{_KB_ID}/published.pdf",
        }
    ]
    vector_db = _FakeVectorDB(documents=original_documents)
    kb = _make_kb(monkeypatch, vector_db)
    original_paths = list(kb.source_paths)
    original_source = kb._source
    kb._db_backed = True
    save_mock = AsyncMock()
    monkeypatch.setattr(kb, "_write_source_paths", save_mock)
    monkeypatch.setattr(kb, "build_or_load", AsyncMock(return_value=set()))

    with pytest.raises(ValueError, match="produced no searchable documents"):
        await kb.replace_files(["/uploads/empty.pdf"])

    assert kb.source_paths == original_paths
    assert kb._source is original_source
    assert vector_db.deleted_document_ids == []
    assert await vector_db.list_documents() == original_documents
    save_mock.assert_not_awaited()


async def test_replace_files_restores_previous_source_state_when_rebuild_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vector_db = _FakeVectorDB(documents=[])
    kb = _make_kb(monkeypatch, vector_db)
    original_paths = list(kb.source_paths)
    original_source = object()
    kb._source = original_source

    async def _fail_rebuild(*, force_rebuild: bool = False) -> set[str]:
        assert force_rebuild is True
        raise RuntimeError("replacement indexing failed")

    monkeypatch.setattr(kb, "build_or_load", _fail_rebuild)

    with pytest.raises(RuntimeError, match="replacement indexing failed"):
        await kb.replace_files(["/uploads/replacement.pdf"])

    assert kb.source_paths == original_paths
    assert kb._source is original_source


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
            {"document_id": "report", "source_file": "report.pdf", "s3_key": f"knowledge_bases/{_KB_ID}/report.pdf"},
            {
                "document_id": "appendix",
                "source_file": "appendix.pdf",
                "s3_key": f"knowledge_bases/{_KB_ID}/appendix.pdf",
            },
            # An unrelated doc that should be cleaned up.
            {
                "document_id": "stale",
                "source_file": "/uploads/stale.pdf",
                "s3_key": f"knowledge_bases/{_KB_ID}/stale.pdf",
            },
        ]
    )
    kb = _make_kb(monkeypatch, vector_db)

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


@pytest.mark.parametrize("failure", ["snapshot", "chunk_delete", "persist"])
async def test_replace_files_surfaces_storage_failure_without_publishing_source_claim(monkeypatch, failure):
    from unittest.mock import AsyncMock

    documents = [
        {"document_id": "keep", "s3_key": f"knowledge_bases/{_KB_ID}/keep.pdf"},
        {"document_id": "drop", "s3_key": f"knowledge_bases/{_KB_ID}/drop.pdf"},
    ]
    vector_db = _FakeVectorDB(documents)
    kb = _make_kb(monkeypatch, vector_db)
    previous_paths = list(kb.source_paths)
    previous_source = object()
    kb._source = previous_source
    kb._db_backed = True
    persist = AsyncMock(side_effect=RuntimeError("storage unavailable") if failure == "persist" else None)
    monkeypatch.setattr(kb, "_write_source_paths", persist)
    build = AsyncMock(wraps=kb.build_or_load)
    monkeypatch.setattr(kb, "build_or_load", build)
    if failure == "snapshot":
        monkeypatch.setattr(vector_db, "list_documents", AsyncMock(side_effect=RuntimeError("storage unavailable")))
    elif failure == "chunk_delete":
        monkeypatch.setattr(
            vector_db, "delete_document_chunks_many", AsyncMock(side_effect=RuntimeError("storage unavailable"))
        )
    with pytest.raises(RuntimeError, match="storage unavailable"):
        await kb.replace_files(["/uploads/keep.pdf"])
    assert kb.source_paths == previous_paths
    assert kb._source is previous_source
    if failure == "snapshot":
        build.assert_not_awaited()
    if failure == "persist":
        persist.assert_awaited_once()
    else:
        persist.assert_not_awaited()
