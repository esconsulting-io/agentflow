import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException, UploadFile
from pydantic import ValidationError
import pytest

from app.endpoints.knowledge_bases import documents as documents_module, update as update_module
from app.endpoints.knowledge_bases.documents import _remove_deleted_document_source_path
from app.endpoints.knowledge_bases.update import (
    UpdateKnowledgeBaseFilesJsonRequest,
    _parse_remove_filenames_form,
    _require_successful_content_update,
    _resolve_remove_targets,
    _validate_kb_update_file_paths,
)
from framework.utils.file_utils import resolve_kb_upload_dir
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_KB_ID = "11111111-1111-1111-1111-111111111111"
_SIBLING_KB_ID = "22222222-2222-2222-2222-222222222222"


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
    allowed_dir = resolve_kb_upload_dir(tenant="test", kb_id=_KB_ID)
    sibling_dir = resolve_kb_upload_dir(tenant="test", kb_id=_SIBLING_KB_ID)
    allowed_dir.mkdir(parents=True)
    sibling_dir.mkdir(parents=True)
    allowed = allowed_dir / "own.txt"
    sibling = sibling_dir / "stale.txt"
    allowed.write_text("own")
    sibling.write_text("stale")

    assert _validate_kb_update_file_paths([str(allowed)], tenant="test", kb_id=_KB_ID) == [str(allowed)]
    with pytest.raises(HTTPException) as exc:
        _validate_kb_update_file_paths([str(sibling)], tenant="test", kb_id=_KB_ID)

    assert exc.value.status_code == 400
    assert exc.value.detail == "Path not allowed for this KB"


def test_validate_kb_update_file_paths_rejects_home_expansion(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    resolve_kb_upload_dir(tenant="test", kb_id=_KB_ID).mkdir(parents=True)

    with pytest.raises(HTTPException) as exc:
        _validate_kb_update_file_paths(
            ["~/uploads/knowledge_bases/kb-a/own.txt"],
            tenant="test",
            kb_id=_KB_ID,
        )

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


def test_append_content_result_must_report_success() -> None:
    _require_successful_content_update({"status": "added"}, path="new.txt")
    _require_successful_content_update({"status": "skipped"}, path="existing.txt")

    with pytest.raises(HTTPException) as exc:
        _require_successful_content_update(
            {"status": "error", "message": "No chunks extracted from file"},
            path="empty.txt",
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == "Failed to append 'empty.txt': No chunks extracted from file"


class _FailingAppendKB:
    name = "kb-a"
    id = _KB_ID
    vector_db_type = "pgvector"

    def __init__(self) -> None:
        self.source_paths: list[str] = []
        self.updated_at = None
        self.add_content = AsyncMock(return_value={"status": "error", "message": "No chunks extracted from file"})
        self.get_stats = AsyncMock(return_value={"total_chunks": 0})


class _FailingReplaceKB(_FailingAppendKB):
    def __init__(self) -> None:
        super().__init__()
        self.replace_files = AsyncMock(side_effect=RuntimeError("replacement indexing failed"))


def _principal():
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"),
        email="test@example.com",
        tenant_name="test",
    )


@pytest.mark.asyncio
async def test_document_upload_stages_under_tenant_and_kb_identity(monkeypatch) -> None:
    from framework.batch import job_store
    from framework.utils import file_utils

    kb = SimpleNamespace(id=_KB_ID, name="kb-a")
    saved_path = "/tmp/source.txt"
    save_uploaded_files = AsyncMock(return_value=[saved_path])
    upload_kb_file = AsyncMock(return_value=f"knowledge_bases/{_KB_ID}/source.txt")
    create_job = AsyncMock()
    monkeypatch.setattr(documents_module, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(file_utils, "validate_uploaded_files", AsyncMock())
    monkeypatch.setattr(file_utils, "save_uploaded_files", save_uploaded_files)
    monkeypatch.setattr(
        documents_module,
        "get_s3_service",
        lambda _tenant: SimpleNamespace(upload_kb_file=upload_kb_file),
    )
    monkeypatch.setattr(job_store, "create_job", create_job)
    monkeypatch.setattr("framework.database.connection.get_current_tenant", lambda: "test")
    files = [UploadFile(file=io.BytesIO(b"content"), filename="source.txt")]

    result = await documents_module.upload_kb_documents(
        request=object(),
        id=_KB_ID,
        files=files,
        current_user=_principal(),
    )

    save_uploaded_files.assert_awaited_once_with(files, tenant="test", kb_id=_KB_ID)
    upload_kb_file.assert_awaited_once_with(kb_id=_KB_ID, local_file_path=saved_path)
    assert result["files_queued"] == 1
    assert create_job.await_args.kwargs["metadata"].budget_context == _principal().runtime_budget_context.model_dump(
        mode="json", by_alias=True
    )


@pytest.mark.asyncio
async def test_document_upload_without_funding_does_not_stage_files(monkeypatch) -> None:
    from framework.utils import file_utils

    monkeypatch.setattr(documents_module, "get_authorized_kb_from_database", AsyncMock(return_value=object()))
    stage_files = AsyncMock()
    monkeypatch.setattr(file_utils, "save_uploaded_files", stage_files)
    principal = _principal().model_copy(update={"runtime_budget_context": None})

    with pytest.raises(HTTPException) as exc:
        await documents_module.upload_kb_documents(request=object(), id=_KB_ID, files=[], current_user=principal)

    assert exc.value.status_code == 503
    assert exc.value.detail == "Trusted budget context is required for document ingestion"
    stage_files.assert_not_awaited()


@pytest.mark.asyncio
async def test_multipart_append_endpoint_rejects_failed_content_update(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    # Exercise the real upload staging helper so this test proves the failed
    # request does not leave its newly written file behind.
    monkeypatch.chdir(tmp_path)
    kb = _FailingAppendKB()
    monkeypatch.setattr(update_module, "get_authorized_kb_from_database", AsyncMock(return_value=kb))

    with pytest.raises(HTTPException) as exc:
        await update_module.update_kb_files(
            request=object(),
            id="kb-a",
            action="append",
            files=[
                UploadFile(file=io.BytesIO(b"too short"), filename="empty.txt"),
                UploadFile(file=io.BytesIO(b"never processed"), filename="pending.txt"),
            ],
            remove_filenames=None,
            current_user=_principal(),
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == "Failed to append 'empty.txt': No chunks extracted from file"
    saved_path = kb.add_content.await_args.kwargs["path"]
    kb_dir = resolve_kb_upload_dir(tenant="test", kb_id=_KB_ID)
    assert Path(saved_path).is_relative_to(kb_dir)
    assert list(kb_dir.iterdir()) == []
    kb.get_stats.assert_not_awaited()


@pytest.mark.asyncio
async def test_save_uploaded_files_confines_untrusted_filename_to_kb_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.chdir(tmp_path)

    from framework.utils import file_utils

    paths = await file_utils.save_uploaded_files(
        [UploadFile(file=io.BytesIO(b"staged content"), filename="../../../../escaped.txt")],
        tenant="test",
        kb_id=_KB_ID,
    )

    kb_directory = resolve_kb_upload_dir(tenant="test", kb_id=_KB_ID)
    saved_path = Path(paths[0]).resolve()
    assert saved_path.is_relative_to(kb_directory)
    assert saved_path.name.endswith("_escaped.txt")
    assert saved_path.read_bytes() == b"staged content"
    assert not (tmp_path / "escaped.txt").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(("prefix", "suffix"), [("../escape_", ".txt"), ("kb_", "/escape.txt")])
async def test_save_temp_file_rejects_path_components(prefix: str, suffix: str) -> None:
    from framework.utils.file_utils import save_temp_file

    with pytest.raises(ValueError, match="must be a single path segment"):
        await save_temp_file(b"content", prefix=prefix, suffix=suffix)


@pytest.mark.asyncio
async def test_multipart_replace_cleans_request_staging_after_indexing_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.chdir(tmp_path)
    kb = _FailingReplaceKB()
    monkeypatch.setattr(update_module, "get_authorized_kb_from_database", AsyncMock(return_value=kb))

    with pytest.raises(RuntimeError, match="replacement indexing failed"):
        await update_module.update_kb_files(
            request=object(),
            id="kb-a",
            action="replace",
            files=[UploadFile(file=io.BytesIO(b"replacement"), filename="replacement.txt")],
            remove_filenames=None,
            current_user=_principal(),
        )

    assert list(resolve_kb_upload_dir(tenant="test", kb_id=_KB_ID).iterdir()) == []
    kb.get_stats.assert_not_awaited()


@pytest.mark.asyncio
async def test_json_append_endpoint_rejects_failed_content_update(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.chdir(tmp_path)
    kb = _FailingAppendKB()
    expected_path_obj = resolve_kb_upload_dir(tenant="test", kb_id=_KB_ID) / "empty.txt"
    expected_path_obj.parent.mkdir(parents=True)
    expected_path_obj.write_text("empty")
    expected_path = str(expected_path_obj)
    monkeypatch.setattr(update_module, "get_authorized_kb_from_database", AsyncMock(return_value=kb))

    with pytest.raises(HTTPException) as exc:
        await update_module.update_kb_files_json(
            http_request=object(),
            request=UpdateKnowledgeBaseFilesJsonRequest(action="append", file_paths=[expected_path]),
            id="kb-a",
            current_user=_principal(),
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == "Failed to append 'empty.txt': No chunks extracted from file"
    kb.add_content.assert_awaited_once_with(path=expected_path, skip_if_exists=True)
    kb.get_stats.assert_not_awaited()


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
    kb._source_loaded = False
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


@pytest.mark.asyncio
async def test_delete_kb_document_denies_scoped_managed_file_before_mutation(monkeypatch):
    vector_db = type(
        "VectorDB",
        (),
        {
            "get_document_info": AsyncMock(return_value={"document_id": "doc-blocked", "source_file": "blocked.pdf"}),
            "delete_document_chunks": AsyncMock(side_effect=AssertionError("must not delete scoped-off file")),
        },
    )()
    kb = type(
        "KB",
        (),
        {
            "id": "kb-1",
            "vector_db_type": "pgvector",
            "_initialized": True,
            "vector_db": vector_db,
            "source_paths": ["blocked.pdf"],
            "_db_backed": False,
        },
    )()
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|managed-file-owner"),
        email="owner@example.com",
        tenant_name="tenant-a",
    )

    monkeypatch.setattr(documents_module, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(documents_module, "runtime_managed_file_is_enabled", lambda *_args, **_kwargs: False)

    with pytest.raises(HTTPException) as exc_info:
        await documents_module.delete_kb_document(
            request=object(),
            id="kb-1",
            document_id="doc-blocked",
            current_user=principal,
        )

    assert exc_info.value.status_code == 404
    vector_db.delete_document_chunks.assert_not_awaited()
