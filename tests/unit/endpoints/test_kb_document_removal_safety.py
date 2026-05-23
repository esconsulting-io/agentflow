from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from app.endpoints.knowledge_bases.documents import _remove_deleted_document_source_path
from app.endpoints.knowledge_bases.update import (
    UpdateKnowledgeBaseFilesJsonRequest,
    _parse_remove_filenames_form,
    _resolve_remove_targets,
    _validate_kb_update_file_paths,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeVectorDB:
    def __init__(self, documents: list[dict]):
        self._documents = documents

    async def list_documents(self) -> list[dict]:
        return list(self._documents)


class _FakeKB:
    vector_db_type = "pgvector"

    def __init__(self, *, source_paths: list[str] | None = None, documents: list[dict] | None = None):
        self.source_paths = source_paths or []
        self.vector_db = _FakeVectorDB(documents or [])


def test_validate_kb_update_file_paths_rejects_sibling_kb_escape(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    allowed_dir = tmp_path / "uploads" / "knowledge_bases" / "kb-a"
    sibling_dir = tmp_path / "uploads" / "knowledge_bases" / "kb-b"
    allowed_dir.mkdir(parents=True)
    sibling_dir.mkdir(parents=True)
    allowed = allowed_dir / "own.txt"
    sibling = sibling_dir / "stale.txt"
    allowed.write_text("own")
    sibling.write_text("stale")

    assert _validate_kb_update_file_paths([str(allowed)], kb_name="kb-a") == [str(allowed)]
    with pytest.raises(HTTPException) as exc:
        _validate_kb_update_file_paths([str(sibling)], kb_name="kb-a")

    assert exc.value.status_code == 400
    assert exc.value.detail == "Path not allowed for this KB"


def test_validate_kb_update_file_paths_rejects_home_expansion(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "uploads" / "knowledge_bases" / "kb-a").mkdir(parents=True)

    with pytest.raises(HTTPException) as exc:
        _validate_kb_update_file_paths(["~/uploads/knowledge_bases/kb-a/own.txt"], kb_name="kb-a")

    assert exc.value.status_code == 400
    assert exc.value.detail == "Path not allowed for this KB"


def test_parse_remove_filenames_form_requires_json_array():
    assert _parse_remove_filenames_form('["own.txt"]') == ["own.txt"]

    for value in (None, "own.txt", '"own.txt"', '[" own.txt"]'):
        with pytest.raises(HTTPException) as exc:
            _parse_remove_filenames_form(value)

        assert exc.value.status_code == 400


def test_update_kb_files_json_request_rejects_repaired_or_mismatched_shapes():
    UpdateKnowledgeBaseFilesJsonRequest(action="append", file_paths=["uploads/knowledge_bases/kb-a/own.txt"])
    UpdateKnowledgeBaseFilesJsonRequest(action="remove", remove_filenames=["own.txt"])

    invalid_payloads = [
        {"action": "append", "file_paths": [" uploads/knowledge_bases/kb-a/own.txt"]},
        {"action": "append", "file_paths": [123]},
        {"action": "append", "remove_filenames": ["own.txt"]},
        {"action": "remove", "file_paths": ["uploads/knowledge_bases/kb-a/own.txt"]},
        {"action": "REMOVE", "remove_filenames": ["own.txt"]},
        {"action": "remove", "remove_filenames": ["own.txt"], "unexpected": True},
    ]
    for payload in invalid_payloads:
        with pytest.raises(ValidationError):
            UpdateKnowledgeBaseFilesJsonRequest.model_validate(payload)


@pytest.mark.asyncio
async def test_resolve_remove_targets_rejects_ambiguous_basename():
    kb = _FakeKB(
        documents=[
            {"document_id": "doc-a", "source_file": "folder-a/guide.pdf", "s3_key": "kb/folder-a/guide.pdf"},
            {"document_id": "doc-b", "source_file": "folder-b/guide.pdf", "s3_key": "kb/folder-b/guide.pdf"},
        ]
    )

    with pytest.raises(HTTPException) as exc:
        await _resolve_remove_targets(kb, ["guide.pdf"])

    assert exc.value.status_code == 400
    assert "Ambiguous file name" in exc.value.detail


@pytest.mark.asyncio
async def test_resolve_remove_targets_allows_exact_document_ref_with_duplicate_basenames():
    """Targets returned must match what ``kb.remove_files`` set-differences
    against — i.e. ``source_paths`` entries (or, when nothing is in
    ``source_paths``, the indexed ``source_file``/``s3_key``). Returning a
    bare ``document_id`` here would silently no-op the removal because
    ``remove_files`` does ``[p for p in source_paths if p not in remove_set]``.
    """
    kb = _FakeKB(
        source_paths=["folder-a/guide.pdf", "folder-b/guide.pdf"],
        documents=[
            {"document_id": "doc-a", "source_file": "folder-a/guide.pdf", "s3_key": "kb/folder-a/guide.pdf"},
            {"document_id": "doc-b", "source_file": "folder-b/guide.pdf", "s3_key": "kb/folder-b/guide.pdf"},
        ],
    )

    assert await _resolve_remove_targets(kb, ["folder-a/guide.pdf"]) == ["folder-a/guide.pdf"]
    assert await _resolve_remove_targets(kb, ["kb/folder-b/guide.pdf"]) == ["folder-b/guide.pdf"]


@pytest.mark.asyncio
async def test_resolve_remove_targets_uses_source_paths_for_unindexed_files():
    kb = _FakeKB(source_paths=["uploads/knowledge_bases/kb/pending.pdf"])

    assert await _resolve_remove_targets(kb, ["pending.pdf"]) == ["uploads/knowledge_bases/kb/pending.pdf"]


@pytest.mark.asyncio
async def test_resolve_remove_targets_rejects_ambiguous_unindexed_source_path_basename():
    kb = _FakeKB(
        source_paths=[
            "uploads/knowledge_bases/a/pending.pdf",
            "uploads/knowledge_bases/b/pending.pdf",
        ]
    )

    with pytest.raises(HTTPException) as exc:
        await _resolve_remove_targets(kb, ["pending.pdf"])

    assert exc.value.status_code == 400
    assert "Ambiguous file name" in exc.value.detail


@pytest.mark.asyncio
async def test_resolve_remove_targets_rejects_mixed_indexed_and_source_path_duplicate_basename():
    kb = _FakeKB(
        source_paths=["uploads/knowledge_bases/b/guide.pdf"],
        documents=[
            {"document_id": "doc-a", "source_file": "uploads/knowledge_bases/a/guide.pdf"},
        ],
    )

    with pytest.raises(HTTPException) as exc:
        await _resolve_remove_targets(kb, ["guide.pdf"])

    assert exc.value.status_code == 400
    assert "Ambiguous file name" in exc.value.detail


@pytest.mark.asyncio
async def test_resolve_remove_targets_allows_exact_mixed_duplicate_refs():
    """Mixed-mode KB: one indexed doc whose source_file is NOT in
    source_paths (legacy/migrated state) plus one source_path that's not yet
    indexed. The resolver must hand back the indexed source_file (so
    remove_files can drop it via the orphan-cleanup snapshot) for the
    document refs, and the source_path itself for the unindexed entry.
    """
    kb = _FakeKB(
        source_paths=["uploads/knowledge_bases/b/guide.pdf"],
        documents=[
            {"document_id": "doc-a", "source_file": "uploads/knowledge_bases/a/guide.pdf"},
        ],
    )

    assert await _resolve_remove_targets(kb, ["doc-a"]) == ["uploads/knowledge_bases/a/guide.pdf"]
    assert await _resolve_remove_targets(kb, ["uploads/knowledge_bases/a/guide.pdf"]) == [
        "uploads/knowledge_bases/a/guide.pdf"
    ]
    assert await _resolve_remove_targets(kb, ["uploads/knowledge_bases/b/guide.pdf"]) == [
        "uploads/knowledge_bases/b/guide.pdf"
    ]


@pytest.mark.asyncio
async def test_resolve_remove_targets_round_trip_actually_removes_doc(monkeypatch):
    """Round-trip pin: endpoint resolver → KB.remove_files → doc is gone.

    Regression guard for the contract between ``_resolve_remove_targets``
    and the new snapshot-based ``remove_files``. ``remove_files`` does
    set-difference on ``source_paths``; if the resolver returned a bare
    ``document_id`` here the user's removal request would silently no-op
    even though the endpoint returned 200 OK.
    """
    import os as _os

    from framework.knowledge.knowledge_base import KnowledgeBase

    deleted_doc_ids: list[str] = []

    class _RoundTripVectorDB:
        def __init__(self, documents: list[dict]):
            self._documents = list(documents)

        async def list_documents(self) -> list[dict]:
            return [dict(d) for d in self._documents]

        async def delete_document_chunks(self, document_id: str) -> int:
            deleted_doc_ids.append(document_id)
            before = len(self._documents)
            self._documents = [d for d in self._documents if d.get("document_id") != document_id]
            return before - len(self._documents)

    # In production, PGVector document_ids are derived deterministically from
    # the source path (basename stem for plain files), so a force_rebuild
    # produces identical ids — that's why the orphan-cleanup snapshot diff
    # works. The fake here mirrors that derivation to stay realistic.
    initial_docs = [
        {"document_id": "keep", "source_file": "/uploads/keep.pdf", "s3_key": "kb/keep.pdf"},
        {"document_id": "drop", "source_file": "/uploads/drop.pdf", "s3_key": "kb/drop.pdf"},
    ]
    vector_db = _RoundTripVectorDB(initial_docs)

    kb = KnowledgeBase.__new__(KnowledgeBase)
    kb._id = "kb-roundtrip"
    kb.vector_db_type = "pgvector"
    kb._vector_db = vector_db
    kb.source_paths = ["/uploads/keep.pdf", "/uploads/drop.pdf"]
    kb._source = None
    kb._db_backed = False  # round-trip test focuses on resolver+vector path; persist is exercised separately.

    async def _fake_build_or_load(*, force_rebuild: bool = False) -> set[str]:  # noqa: ARG001
        return {_os.path.splitext(_os.path.basename(p))[0] for p in kb.source_paths if p}

    monkeypatch.setattr(kb, "build_or_load", _fake_build_or_load)
    monkeypatch.setattr(kb, "_create_source", lambda: None)
    monkeypatch.setattr("framework.database.connection.get_current_tenant", lambda: "acme")

    class _S3:
        async def delete_kb_files(self, kb_id, s3_keys=None):  # noqa: ARG002
            return len(s3_keys) if s3_keys else 0

    monkeypatch.setattr("framework.services.s3_service.get_s3_service", lambda _t: _S3())

    targets = await _resolve_remove_targets(kb, ["drop.pdf"])
    assert targets == ["/uploads/drop.pdf"], (
        "Resolver must return source_paths so remove_files can set-difference "
        "them out — returning a document_id here would silently no-op."
    )

    await kb.remove_files(targets)

    assert "drop" in deleted_doc_ids, "drop.pdf's chunks must be deleted from PGVector"
    assert kb.source_paths == ["/uploads/keep.pdf"], "drop.pdf must be removed from source_paths"


def test_remove_deleted_document_source_path_removes_only_exact_duplicate_basename_match():
    source_paths = ["folder-a/report.pdf", "folder-b/report.pdf"]
    doc_info = {"source_file": "folder-a/report.pdf", "s3_key": "kb/folder-a/report.pdf"}

    assert _remove_deleted_document_source_path(source_paths, doc_info, "doc-a") == ["folder-b/report.pdf"]


def test_remove_deleted_document_source_path_keeps_ambiguous_basename_only_matches():
    source_paths = ["folder-a/report.pdf", "folder-b/report.pdf"]
    doc_info = {"source_file": "report.pdf", "s3_key": None}

    assert _remove_deleted_document_source_path(source_paths, doc_info, "doc-a") == source_paths
