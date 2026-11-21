from __future__ import annotations

import asyncio
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid
import zipfile

from fastapi import HTTPException, Request, Response, UploadFile
import pytest

from app.endpoints.knowledge_bases import create_from_files
from framework.knowledge.sources.image_text import PdfRegionImageTextConfig
from framework.knowledge.upload_staging import ZipExtractionError, safe_extract_zip
from tests.fixtures.knowledge_base_detail import knowledge_base_detail_fixture
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _stub_creation_external_preflight(monkeypatch: pytest.MonkeyPatch):
    """Endpoint tests isolate request behavior from the separately tested S3 policy read."""

    monkeypatch.setattr(
        create_from_files,
        "default_file_image_text_config",
        AsyncMock(return_value=PdfRegionImageTextConfig(model="anthropic/claude-sonnet-4-6")),
    )

    async def _validate(_service, *, retention_days: int | None = None) -> None:
        del retention_days

    monkeypatch.setattr(
        "framework.services.s3_service.S3Service.validate_temporary_object_retention",
        _validate,
    )


def _empty_request() -> Request:
    return Request({"type": "http", "headers": []})


def test_durable_source_prep_cleans_staging_directory_on_hash_failure(monkeypatch, tmp_path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("enterprise readiness")
    staging_root = tmp_path / "staging"
    monkeypatch.setattr(create_from_files.hashlib, "sha256", lambda: (_ for _ in ()).throw(OSError("hash failed")))

    with pytest.raises(OSError, match="hash failed"):
        create_from_files._prepare_durable_source_manifests(
            [str(source)],
            source_type="file",
            operation_id=uuid.uuid4(),
            original_filenames=["source.txt"],
            staging_root=staging_root,
        )

    assert list(staging_root.iterdir()) == []


def test_durable_source_manifest_uses_canonical_s3_key_normalization(tmp_path: Path) -> None:
    source = tmp_path / "ﬁle.txt"
    source.write_text("enterprise readiness")
    operation_id = uuid.uuid4()

    staging_dir, _staged_paths, manifests = create_from_files._prepare_durable_source_manifests(
        [str(source)],
        source_type="file",
        operation_id=operation_id,
        original_filenames=["file.txt"],
        staging_root=tmp_path / "staging",
    )

    try:
        digest = hashlib.sha256(b"enterprise readiness").hexdigest()
        assert manifests[0].object_key == (
            f"temp/kb_creation_operations/{operation_id}/sources/0000-{digest[:16]}-file.txt"
        )
    finally:
        create_from_files.shutil.rmtree(staging_dir.parent, ignore_errors=True)


def test_durable_replays_derive_the_same_manifest_key_from_content_identity(tmp_path: Path) -> None:
    operation_id = uuid.uuid4()
    sources = [tmp_path / "random-a_notes.txt", tmp_path / "random-b_notes.txt"]
    for source in sources:
        source.write_text("identical replay content")

    prepared = [
        create_from_files._prepare_durable_source_manifests(
            [str(source)],
            source_type="file",
            operation_id=operation_id,
            original_filenames=["notes.txt"],
            staging_root=tmp_path / f"staging-{index}",
        )
        for index, source in enumerate(sources)
    ]
    try:
        assert prepared[0][2][0].object_key == prepared[1][2][0].object_key
    finally:
        for staging_dir, _paths, _manifests in prepared:
            create_from_files.shutil.rmtree(staging_dir.parent, ignore_errors=True)


def test_durable_source_manifest_truncates_long_names_without_losing_extension(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("durable source")
    original_name = f"{'é' * 150}.txt"

    staging_dir, staged_paths, manifests = create_from_files._prepare_durable_source_manifests(
        [str(source)],
        source_type="file",
        operation_id=uuid.uuid4(),
        original_filenames=[original_name],
        staging_root=tmp_path / "staging",
    )

    try:
        assert len(staged_paths[0].name.encode()) <= 255
        assert staged_paths[0].suffix == ".txt"
        assert manifests[0].source_definition["filename"] == original_name
    finally:
        create_from_files.shutil.rmtree(staging_dir.parent, ignore_errors=True)


@pytest.mark.asyncio
async def test_durable_upload_claims_and_settles_around_external_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    staged_path = tmp_path / "source.txt"
    staged_path.write_text("durable source")
    object_key = "temp/kb_creation_operations/operation-1/sources/source.txt"
    events: list[str] = []

    async def claim(*_args):
        events.append("claim")
        return "lease-1"

    async def finish(*_args, **_kwargs):
        events.append("finish")
        return True

    class _S3:
        async def upload_file(self, _path: str, *parts: str, **_kwargs) -> str:
            events.append("upload")
            return "/".join(parts)

    monkeypatch.setattr(creation, "claim_retained_input_upload", claim)
    monkeypatch.setattr(creation, "finish_retained_input_upload", finish)

    accepted = await create_from_files._upload_durable_source_manifests(
        s3_service=_S3(),
        operation_id="operation-1",
        tenant_id="tenant-1",
        staged_paths=[staged_path],
        manifests=[SimpleNamespace(object_key=object_key)],
    )

    assert accepted is True
    assert not staged_path.exists()
    assert events == ["claim", "upload", "finish"]


@pytest.mark.asyncio
async def test_durable_upload_uses_observable_s3_completion_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    staged_path = tmp_path / "source.txt"
    staged_path.write_text("durable source")
    object_key = "temp/kb_creation_operations/operation-1/sources/source.txt"
    completion = asyncio.get_running_loop().create_future()
    completion.set_result(None)
    await_upload = AsyncMock(return_value=object_key)

    class _S3:
        def start_file_upload(self, *_args, **_kwargs) -> SimpleNamespace:
            return SimpleNamespace(completion=completion)

        await_file_upload = await_upload

    monkeypatch.setattr(creation, "claim_retained_input_upload", AsyncMock(return_value="lease-1"))
    finish = AsyncMock(return_value=True)
    monkeypatch.setattr(creation, "finish_retained_input_upload", finish)

    assert await create_from_files._upload_durable_source_manifests(
        s3_service=_S3(),
        operation_id="operation-1",
        tenant_id="tenant-1",
        staged_paths=[staged_path],
        manifests=[SimpleNamespace(object_key=object_key)],
    )
    await_upload.assert_awaited_once()
    assert finish.await_args.kwargs == {"succeeded": True}


@pytest.mark.asyncio
async def test_durable_upload_skips_manifest_already_in_custody(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    staged_path = tmp_path / "source.txt"
    staged_path.write_text("durable source")
    upload = AsyncMock()
    finish = AsyncMock()
    monkeypatch.setattr(
        creation,
        "claim_retained_input_upload",
        AsyncMock(return_value=creation.RETAINED_INPUT_ALREADY_PRESENT),
    )
    monkeypatch.setattr(creation, "finish_retained_input_upload", finish)

    accepted = await create_from_files._upload_durable_source_manifests(
        s3_service=SimpleNamespace(upload_file=upload),
        operation_id="operation-1",
        tenant_id="tenant-1",
        staged_paths=[staged_path],
        manifests=[SimpleNamespace(object_key="temp/kb_creation_operations/operation-1/sources/source.txt")],
    )

    assert accepted is True
    assert not staged_path.exists()
    upload.assert_not_awaited()
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_durable_upload_stops_when_live_custody_cannot_be_claimed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    staged_path = tmp_path / "source.txt"
    staged_path.write_text("durable source")
    upload = AsyncMock()
    monkeypatch.setattr(creation, "claim_retained_input_upload", AsyncMock(return_value=None))

    accepted = await create_from_files._upload_durable_source_manifests(
        s3_service=SimpleNamespace(upload_file=upload),
        operation_id="operation-1",
        tenant_id="tenant-1",
        staged_paths=[staged_path],
        manifests=[SimpleNamespace(object_key="temp/kb_creation_operations/operation-1/sources/source.txt")],
    )

    assert accepted is False
    upload.assert_not_awaited()


@pytest.mark.asyncio
async def test_durable_upload_deletes_unexpected_object_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    staged_path = tmp_path / "source.txt"
    staged_path.write_text("durable source")
    delete = AsyncMock()
    finish = AsyncMock(return_value=False)

    class _S3:
        async def upload_file(self, *_args, **_kwargs) -> str:
            return "temp/unexpected.txt"

        delete_file = delete

    monkeypatch.setattr(creation, "claim_retained_input_upload", AsyncMock(return_value="lease-1"))
    monkeypatch.setattr(creation, "finish_retained_input_upload", finish)

    with pytest.raises(RuntimeError, match="unexpected object key"):
        await create_from_files._upload_durable_source_manifests(
            s3_service=_S3(),
            operation_id="operation-1",
            tenant_id="tenant-1",
            staged_paths=[staged_path],
            manifests=[SimpleNamespace(object_key="temp/expected.txt")],
        )

    delete.assert_awaited_once_with("temp/unexpected.txt")
    assert finish.await_args.kwargs == {"succeeded": False, "executor_settled": True}


@pytest.mark.asyncio
async def test_late_timed_out_upload_is_deleted_when_custody_rejects_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    staged_path = tmp_path / "source.txt"
    staged_path.write_text("durable source")
    object_key = "temp/kb_creation_operations/operation-1/sources/source.txt"
    completion = asyncio.get_running_loop().create_future()
    delete = AsyncMock()
    background_tasks: list[asyncio.Task[object]] = []

    class _S3:
        def start_file_upload(self, *_args, **_kwargs) -> SimpleNamespace:
            return SimpleNamespace(completion=completion)

        async def await_file_upload(self, _pending: object) -> str:
            raise TimeoutError("upload deadline")

        delete_file = delete

    def capture_background(coro, **_kwargs):
        task = asyncio.create_task(coro)
        background_tasks.append(task)
        return task

    monkeypatch.setattr(creation, "claim_retained_input_upload", AsyncMock(return_value="lease-1"))
    finish = AsyncMock(return_value=False)
    monkeypatch.setattr(creation, "finish_retained_input_upload", finish)
    monkeypatch.setattr(create_from_files, "fire_and_forget", capture_background)

    with pytest.raises(TimeoutError, match="upload deadline"):
        await create_from_files._upload_durable_source_manifests(
            s3_service=_S3(),
            operation_id="operation-1",
            tenant_id="tenant-1",
            staged_paths=[staged_path],
            manifests=[SimpleNamespace(object_key=object_key)],
        )

    assert len(background_tasks) == 1
    completion.set_result(None)
    await background_tasks[0]
    assert finish.await_args.kwargs == {"succeeded": True, "executor_settled": True}
    delete.assert_awaited_once_with(object_key)


@pytest.mark.asyncio
async def test_cancelled_observable_upload_is_settled_after_executor_finishes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    staged_path = tmp_path / "source.txt"
    staged_path.write_text("durable source")
    object_key = "temp/kb_creation_operations/operation-1/sources/source.txt"
    completion = asyncio.get_running_loop().create_future()
    waiting = asyncio.Event()
    background_tasks: list[asyncio.Task[object]] = []

    class _S3:
        def start_file_upload(self, *_args, **_kwargs) -> SimpleNamespace:
            return SimpleNamespace(completion=completion)

        async def await_file_upload(self, _pending: object) -> str:
            waiting.set()
            await asyncio.shield(completion)
            return object_key

        delete_file = AsyncMock()

    def capture_background(coro, **_kwargs):
        task = asyncio.create_task(coro)
        background_tasks.append(task)
        return task

    monkeypatch.setattr(creation, "claim_retained_input_upload", AsyncMock(return_value="lease-1"))
    finish = AsyncMock(return_value=True)
    monkeypatch.setattr(creation, "finish_retained_input_upload", finish)
    monkeypatch.setattr(create_from_files, "fire_and_forget", capture_background)

    upload = asyncio.create_task(
        create_from_files._upload_durable_source_manifests(
            s3_service=_S3(),
            operation_id="operation-1",
            tenant_id="tenant-1",
            staged_paths=[staged_path],
            manifests=[SimpleNamespace(object_key=object_key)],
        )
    )
    await waiting.wait()
    upload.cancel()
    with pytest.raises(asyncio.CancelledError):
        await upload

    completion.set_result(None)
    await background_tasks[0]
    assert finish.await_args.kwargs == {"succeeded": True, "executor_settled": True}


@pytest.mark.asyncio
async def test_failed_staging_transition_does_not_compensate_an_advanced_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.knowledge import creation

    queued = {"id": str(uuid.uuid4()), "status": "queued"}
    fail = AsyncMock(return_value=queued)
    compensate = AsyncMock()
    monkeypatch.setattr(creation, "fail_operation", fail)
    monkeypatch.setattr(creation, "compensate_operation", compensate)

    result = await create_from_files._transition_failed_staging_operation(
        queued,
        tenant_id="tenant-1",
        diagnostic_ref="late-creator-failure",
    )

    assert result == queued
    assert fail.await_args.kwargs["expected_status"] == "staging"
    compensate.assert_not_awaited()


def test_safe_zip_extraction_rejects_path_traversal(tmp_path: Path) -> None:
    archive_path = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("../escape.txt", "owned")

    with pytest.raises(ZipExtractionError) as exc_info:
        safe_extract_zip(archive_path, tmp_path / "extract")

    assert exc_info.value.status_code == 400
    assert "Unsafe zip entry path" in exc_info.value.detail


def test_safe_zip_extraction_rejects_too_many_entries(tmp_path: Path) -> None:
    archive_path = tmp_path / "many.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("a.txt", "a")
        zf.writestr("b.txt", "b")

    with pytest.raises(ZipExtractionError) as exc_info:
        safe_extract_zip(archive_path, tmp_path / "extract", max_entries=1)

    assert exc_info.value.status_code == 413
    assert "more than 1 entries" in exc_info.value.detail


def test_safe_zip_extraction_rejects_suspicious_compression_ratio(tmp_path: Path) -> None:
    archive_path = tmp_path / "compressed.zip"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("payload.txt", b"a" * (1024 * 1024))

    with pytest.raises(ZipExtractionError) as exc_info:
        safe_extract_zip(archive_path, tmp_path / "extract")

    assert exc_info.value.status_code == 413
    assert "compression ratio" in exc_info.value.detail


def test_safe_zip_extraction_rejects_non_empty_entry_with_zero_compressed_size(tmp_path: Path) -> None:
    archive_path = tmp_path / "zero-compressed.zip"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("payload.txt", "hello")

    archive_bytes = bytearray(archive_path.read_bytes())
    central_directory_offset = archive_bytes.index(b"PK\x01\x02")
    archive_bytes[central_directory_offset + 20 : central_directory_offset + 24] = (0).to_bytes(4, "little")
    archive_path.write_bytes(archive_bytes)

    with pytest.raises(ZipExtractionError) as exc_info:
        safe_extract_zip(archive_path, tmp_path / "extract")

    assert exc_info.value.status_code == 400
    assert "invalid compressed size" in exc_info.value.detail


def test_safe_zip_extraction_skips_unsupported_files_before_total_size_limit(tmp_path: Path) -> None:
    archive_path = tmp_path / "mixed.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("skip.bin", "unsupported content")
        zf.writestr("keep.txt", "small")

    extracted = safe_extract_zip(
        archive_path,
        tmp_path / "extract",
        allowed_extensions={".txt"},
        max_total_size=6,
    )

    assert [path.name for path in extracted] == ["keep.txt"]
    assert extracted[0].read_text() == "small"


@pytest.mark.asyncio
async def test_append_archive_bytes_rejects_invalid_zip() -> None:
    temp_paths: list[str] = []
    temp_dirs: list[str] = []
    opened_files: list[object] = []

    try:
        with pytest.raises(HTTPException) as exc_info:
            await create_from_files._append_archive_bytes(
                b"not a zip",
                all_files=[],
                opened_archive_files=opened_files,
                temp_paths=temp_paths,
                temp_dirs=temp_dirs,
                label="archive",
            )
    finally:
        create_from_files._close_files(opened_files)
        create_from_files._cleanup_archive_temps(temp_paths, temp_dirs)

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Invalid or unsupported archive"


class _BrokenReadFile:
    """File double whose reads always fail with OSError."""

    def read(self, _size: int = -1) -> bytes:
        raise OSError("unreadable upload")

    def seek(self, _offset: int) -> None:
        return None

    def close(self) -> None:
        return None


async def _call_create_kb_from_files(**overrides):
    kwargs = {
        "request": _empty_request(),
        "response": Response(),
        "files": [UploadFile(file=io.BytesIO(b"plain text"), filename="notes.txt")],
        "archive": None,
        "archive_bytes": None,
        "name": "hardening-kb",
        "description": "Hardening KB",
        "tags": "",
        "group": "Knowledge Bases",
        "icon": None,
        "icon_color": None,
        "animation_type": None,
        "chunk_size": 1000,
        "overlap_percentage": 0.15,
        "chunk_overlap": None,
        "chunking_strategy": None,
        "embedding_model": None,
        "vector_db_type": "pgvector",
        "enable_llm_enrichment": True,
        "enrichment_schema": None,
        "chunk_context_model": None,
        "reranker_model": None,
        "multi_vector_fields": None,
        "kb_metadata": None,
        "default_title_alpha": None,
        "default_field_alphas": None,
        "current_user": authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|test"), email="test@example.com", tenant_name="test"
        ),
        "idempotency_key": None,
    }
    kwargs.update(overrides)
    return await create_from_files.create_kb_from_files(**kwargs)


def _patch_inline_creation_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[dict[str, object]]:
    """Stub the flag-off creation chain so an accepted request would succeed."""
    created: list[dict[str, object]] = []

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    async def _save_uploaded_files(*_args, **_kwargs) -> list[str]:
        return [str(tmp_path / "saved.txt")]

    def _create_kb_instance(**kwargs) -> SimpleNamespace:
        created.append(kwargs)
        return SimpleNamespace(id="00000000-0000-0000-0000-000000000042", name=kwargs["name"], to_dict=lambda: {})

    async def _process_and_index_kb(*_args, **_kwargs) -> dict[str, object]:
        return {"files_uploaded": 1, "status": "completed"}

    monkeypatch.setattr(create_from_files, "validate_kb_config", _noop_async)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", _save_uploaded_files)
    monkeypatch.setattr(create_from_files, "create_kb_instance", _create_kb_instance)
    monkeypatch.setattr(create_from_files, "process_and_index_kb", _process_and_index_kb)
    monkeypatch.setattr(create_from_files, "register_kb_in_registry", _noop_async)
    monkeypatch.setattr(create_from_files, "assign_kb_to_main_agent", _noop_async)
    monkeypatch.setattr(
        create_from_files,
        "authorized_knowledge_base_detail",
        AsyncMock(side_effect=lambda kb, _request, _user: knowledge_base_detail_fixture(kb.id)),
    )
    return created


@pytest.mark.asyncio
async def test_unreadable_zip_in_files_returns_400_and_creates_no_kb(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    created = _patch_inline_creation_success(monkeypatch, tmp_path)

    with pytest.raises(HTTPException) as exc_info:
        await _call_create_kb_from_files(
            files=[
                UploadFile(file=io.BytesIO(b"plain text"), filename="notes.txt"),
                UploadFile(file=_BrokenReadFile(), filename="broken.zip"),
            ],
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Failed to read uploaded file 'broken.zip'"
    assert created == []


@pytest.mark.asyncio
async def test_create_from_files_forwards_explicit_embedding_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    validated: list[tuple[str | None, str | None]] = []
    validation_order: list[str] = []

    async def _validate_config(**_kwargs) -> None:
        validation_order.append("config")

    async def _validate_embedding_model(model: str | None, tenant_id: str | None) -> None:
        validation_order.append("embedding")
        validated.append((model, tenant_id))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: False)
    monkeypatch.setattr(create_from_files, "validate_kb_embedding_model", _validate_embedding_model)
    created = _patch_inline_creation_success(monkeypatch, tmp_path)
    monkeypatch.setattr(create_from_files, "validate_kb_config", _validate_config)

    response = await _call_create_kb_from_files(
        embedding_model="openai/text-embedding-3-large",
    )

    assert str(response.id) == "00000000-0000-0000-0000-000000000042"
    assert validation_order == ["config", "embedding"]
    assert validated == [("openai/text-embedding-3-large", "test")]
    assert created[0]["embedding_model"] == "openai/text-embedding-3-large"


@pytest.mark.asyncio
async def test_unreadable_archive_param_returns_400_and_creates_no_kb(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    created = _patch_inline_creation_success(monkeypatch, tmp_path)

    with pytest.raises(HTTPException) as exc_info:
        await _call_create_kb_from_files(archive=UploadFile(file=_BrokenReadFile(), filename="archive.zip"))

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Failed to read uploaded archive"
    assert created == []


@pytest.mark.asyncio
async def test_explicitly_supplied_empty_archive_returns_400(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    created = _patch_inline_creation_success(monkeypatch, tmp_path)

    with pytest.raises(HTTPException) as exc_info:
        await _call_create_kb_from_files(archive=UploadFile(file=io.BytesIO(b""), filename="empty.zip"))

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Archive file is empty"
    assert created == []


@pytest.mark.asyncio
async def test_empty_zip_in_files_list_returns_400(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    created = _patch_inline_creation_success(monkeypatch, tmp_path)

    with pytest.raises(HTTPException) as exc_info:
        await _call_create_kb_from_files(
            files=[
                UploadFile(file=io.BytesIO(b"plain text"), filename="notes.txt"),
                UploadFile(file=io.BytesIO(b""), filename="empty.zip"),
            ],
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Archive file is empty"
    assert created == []


def _queued_operation(operation_id: object) -> dict[str, object]:
    now = "2026-07-15T12:00:00Z"
    return {
        "id": str(operation_id),
        "name": "hardening-kb",
        "source_type": "files",
        "status": "queued",
        "terminal_intent": None,
        "attempt": {"id": str(uuid.uuid4()), "number": 1, "stage": "queued", "progress_percent": 5},
        "allowed_actions": ["cancel"],
        "safe_error": None,
        "retention_expires_at": None,
        "version": 1,
        "created_at": now,
        "updated_at": now,
    }


@pytest.mark.asyncio
async def test_flag_on_create_is_open_to_non_admin_users(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    async def _save_uploaded_files(_files: list[UploadFile], **_kwargs) -> list[str]:
        source = tmp_path / "saved.txt"
        source.write_text("durable source")
        return [str(source)]

    async def _begin_operation(**kwargs) -> tuple[dict[str, object], bool]:
        return _queued_operation(kwargs["operation_id"]), True

    # No admin-guard patching: the default fixture principal carries no
    # tenant-admin scope, so this proves the durable regime accepts any
    # authenticated user.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    monkeypatch.setattr(create_from_files, "validate_kb_config", _noop_async)
    monkeypatch.setattr(create_from_files, "validate_kb_embedding_model", _noop_async)
    monkeypatch.setattr(create_from_files, "validate_uploaded_files", _noop_async)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", _save_uploaded_files)
    monkeypatch.setattr(creation, "begin_operation_with_status", _begin_operation)

    response = await _call_create_kb_from_files(idempotency_key="open-create")

    assert response.status_code == 202


@pytest.mark.asyncio
async def test_flag_on_create_fails_closed_when_storage_retention_is_unverified(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation
    from framework.services.s3_service import S3Service, TenantStorageUnavailable

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    async def _save_uploaded_files(_files: list[UploadFile], **_kwargs) -> list[str]:
        source = tmp_path / "saved.txt"
        source.write_text("durable source")
        return [str(source)]

    async def _reject_retention(_service: S3Service, *, retention_days: int | None = None) -> None:
        del retention_days
        raise TenantStorageUnavailable(
            "test",
            "agentflow-test-test-pipeline",
            "is missing the durable creation retention rule.",
            retryable=False,
        )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    monkeypatch.setattr(create_from_files, "validate_kb_config", _noop_async)
    monkeypatch.setattr(create_from_files, "validate_kb_embedding_model", _noop_async)
    monkeypatch.setattr(create_from_files, "validate_uploaded_files", _noop_async)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", _save_uploaded_files)
    monkeypatch.setattr(S3Service, "validate_temporary_object_retention", _reject_retention)

    with pytest.raises(TenantStorageUnavailable, match="missing the durable creation retention rule"):
        await _call_create_kb_from_files(idempotency_key="retention-unverified")


@pytest.mark.asyncio
async def test_replay_with_live_upload_custody_returns_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    async def noop(*_args, **_kwargs) -> None:
        return None

    async def save_uploaded_files(_files: list[UploadFile], **_kwargs) -> list[str]:
        source = tmp_path / "saved.txt"
        source.write_text("durable source")
        return [str(source)]

    operation_id = uuid.uuid5(uuid.NAMESPACE_URL, "test:kb-create:live-custody")
    staging = _queued_operation(operation_id)
    staging["status"] = "staging"
    staging["attempt"]["stage"] = "staging"

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    monkeypatch.setattr(create_from_files, "validate_kb_config", noop)
    monkeypatch.setattr(create_from_files, "validate_kb_embedding_model", noop)
    monkeypatch.setattr(create_from_files, "validate_uploaded_files", noop)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", save_uploaded_files)
    monkeypatch.setattr(
        creation,
        "begin_operation_with_status",
        AsyncMock(return_value=(staging, False)),
    )
    monkeypatch.setattr(creation, "claim_retained_input_upload", AsyncMock(return_value=None))
    monkeypatch.setattr(creation, "get_operation", AsyncMock(return_value=staging))

    response = await _call_create_kb_from_files(idempotency_key="live-custody")

    assert response.status_code == 202
    assert response.headers["retry-after"] == "2"
    assert json.loads(response.body)["status"] == "staging"


@pytest.mark.asyncio
async def test_failed_replay_never_fails_or_compensates_shared_operation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    async def noop(*_args, **_kwargs) -> None:
        return None

    async def save_uploaded_files(_files: list[UploadFile], **_kwargs) -> list[str]:
        source = tmp_path / "saved.txt"
        source.write_text("durable source")
        return [str(source)]

    async def fail_upload(**_kwargs) -> bool:
        raise RuntimeError("transient replay upload failure")

    operation_id = uuid.uuid5(uuid.NAMESPACE_URL, "test:kb-create:failed-replay")
    staging = _queued_operation(operation_id)
    staging["status"] = "staging"
    staging["attempt"]["stage"] = "staging"
    fail_operation = AsyncMock()
    compensate_operation = AsyncMock()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    monkeypatch.setattr(create_from_files, "validate_kb_config", noop)
    monkeypatch.setattr(create_from_files, "validate_kb_embedding_model", noop)
    monkeypatch.setattr(create_from_files, "validate_uploaded_files", noop)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", save_uploaded_files)
    monkeypatch.setattr(
        creation,
        "begin_operation_with_status",
        AsyncMock(return_value=(staging, False)),
    )
    monkeypatch.setattr(create_from_files, "_upload_durable_source_manifests", fail_upload)
    monkeypatch.setattr(creation, "get_operation", AsyncMock(return_value=staging))
    monkeypatch.setattr(creation, "fail_operation", fail_operation)
    monkeypatch.setattr(creation, "compensate_operation", compensate_operation)

    response = await _call_create_kb_from_files(idempotency_key="failed-replay")

    assert response.status_code == 202
    assert response.headers["retry-after"] == "2"
    assert json.loads(response.body)["status"] == "staging"
    fail_operation.assert_not_awaited()
    compensate_operation.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_durable_replays_use_private_local_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    async def noop(*_args, **_kwargs) -> None:
        return None

    staging_ids: list[str] = []
    manifest_keys: list[tuple[str, ...]] = []

    async def save_uploaded_files(_files: list[UploadFile], **kwargs) -> list[str]:
        staging_id = kwargs["kb_id"]
        staging_ids.append(staging_id)
        upload_dir = create_from_files.resolve_kb_upload_dir(tenant=kwargs["tenant"], kb_id=staging_id)
        upload_dir.mkdir(parents=True)
        source = upload_dir / "randomized-notes.txt"
        source.write_text("identical replay content")
        await asyncio.sleep(0)
        return [str(source)]

    async def begin_operation(**kwargs) -> tuple[dict[str, object], bool]:
        manifest_keys.append(tuple(manifest.object_key for manifest in kwargs["manifests"]))
        return _queued_operation(kwargs["operation_id"]), len(manifest_keys) == 1

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    monkeypatch.setattr(create_from_files, "validate_kb_config", noop)
    monkeypatch.setattr(create_from_files, "validate_kb_embedding_model", noop)
    monkeypatch.setattr(create_from_files, "validate_uploaded_files", noop)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", save_uploaded_files)
    monkeypatch.setattr(creation, "begin_operation_with_status", begin_operation)

    responses = await asyncio.gather(
        _call_create_kb_from_files(idempotency_key="same-key"),
        _call_create_kb_from_files(idempotency_key="same-key"),
    )

    assert [response.status_code for response in responses] == [202, 202]
    assert len(set(staging_ids)) == 2
    assert manifest_keys[0] == manifest_keys[1]
    assert all(
        not create_from_files.resolve_kb_upload_dir(tenant="test", kb_id=staging_id).exists()
        for staging_id in staging_ids
    )


@pytest.mark.asyncio
async def test_missing_idempotency_key_rejected_before_files_touch_disk(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    monkeypatch.setattr(create_from_files, "validate_kb_config", _noop_async)

    with pytest.raises(HTTPException) as exc_info:
        await _call_create_kb_from_files(idempotency_key=None)

    assert exc_info.value.status_code == 400
    assert "Idempotency-Key" in exc_info.value.detail
    assert not (tmp_path / "uploads").exists()


@pytest.mark.asyncio
async def test_durable_settings_carry_enable_llm_enrichment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    async def _save_uploaded_files(_files: list[UploadFile], **_kwargs) -> list[str]:
        source = tmp_path / "saved.txt"
        source.write_text("durable source")
        return [str(source)]

    captured: dict[str, object] = {}

    async def _begin_operation(**kwargs) -> tuple[dict[str, object], bool]:
        captured.update(kwargs)
        return _queued_operation(kwargs["operation_id"]), True

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    monkeypatch.setattr(create_from_files, "validate_kb_config", _noop_async)
    monkeypatch.setattr(create_from_files, "validate_kb_embedding_model", _noop_async)
    monkeypatch.setattr(create_from_files, "validate_uploaded_files", _noop_async)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", _save_uploaded_files)
    monkeypatch.setattr(creation, "begin_operation_with_status", _begin_operation)

    response = await _call_create_kb_from_files(
        enable_llm_enrichment=False,
        embedding_model="openai/text-embedding-3-large",
        idempotency_key="carry-enrichment",
    )

    assert response.status_code == 202
    settings = captured["settings"]
    assert settings["enable_llm_enrichment"] is False
    assert settings["embedding_model"] == "openai/text-embedding-3-large"


@pytest.mark.asyncio
async def test_create_from_files_releases_archive_resources_after_save(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as zf:
        zf.writestr("notes.txt", "hello from the archive")

    captured: dict[str, object] = {}

    async def _validate_kb_config(**_kwargs) -> None:
        return None

    async def _save_uploaded_files(all_files: list[UploadFile], **_kwargs) -> list[str]:
        assert len(all_files) == 1
        archive_upload = all_files[0]
        archive_file = archive_upload.file
        archive_path = Path(archive_file.name)
        captured["archive_file"] = archive_file
        captured["extract_dir"] = archive_path.parent
        assert not archive_file.closed
        return [str(tmp_path / "saved.txt")]

    class _FakeKb:
        id = "00000000-0000-0000-0000-000000000010"
        name = "archive-kb"

        def to_dict(self) -> dict[str, str]:
            return {"name": self.name}

    def _create_kb_instance(**_kwargs) -> _FakeKb:
        return _FakeKb()

    async def _process_and_index_kb(*_args, **_kwargs) -> set[str]:
        archive_file = captured["archive_file"]
        extract_dir = captured["extract_dir"]
        assert archive_file.closed
        assert isinstance(extract_dir, Path)
        assert not extract_dir.exists()
        return {"doc-notes.txt"}

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(create_from_files, "validate_kb_config", _validate_kb_config)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", _save_uploaded_files)
    monkeypatch.setattr(create_from_files, "create_kb_instance", _create_kb_instance)
    monkeypatch.setattr(create_from_files, "process_and_index_kb", _process_and_index_kb)
    monkeypatch.setattr(create_from_files, "register_kb_in_registry", _noop_async)
    monkeypatch.setattr(create_from_files, "assign_kb_to_main_agent", _noop_async)
    monkeypatch.setattr(
        create_from_files,
        "authorized_knowledge_base_detail",
        AsyncMock(side_effect=lambda kb, _request, _user: knowledge_base_detail_fixture(kb.id)),
    )

    response = await create_from_files.create_kb_from_files(
        request=_empty_request(),
        response=Response(),
        files=[UploadFile(file=io.BytesIO(archive_buffer.getvalue()), filename="archive.zip")],
        archive=None,
        archive_bytes=None,
        name="archive-kb",
        description="Archive KB",
        tags="",
        group="Knowledge Bases",
        icon=None,
        icon_color=None,
        animation_type=None,
        chunk_size=1000,
        overlap_percentage=0.15,
        chunk_overlap=None,
        chunking_strategy=None,
        embedding_model=None,
        vector_db_type="pgvector",
        enable_llm_enrichment=True,
        enrichment_schema=None,
        chunk_context_model=None,
        reranker_model=None,
        multi_vector_fields=None,
        kb_metadata=None,
        default_title_alpha=None,
        default_field_alphas=None,
        current_user=authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|test"),
            email="test@example.com",
            tenant_name="test",
            token_scopes=("agentflow:admin",),
        ),
    )

    assert str(response.id) == "00000000-0000-0000-0000-000000000010"


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_error", [None, RuntimeError("cleanup unavailable")])
async def test_create_from_files_attempts_cleanup_and_preserves_indexing_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cleanup_error: RuntimeError | None,
) -> None:
    class _FakeKb:
        id = "00000000-0000-0000-0000-000000000011"
        name = "failed-kb"

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    async def _save_uploaded_files(*_args, **_kwargs) -> list[str]:
        return [str(tmp_path / "source.txt")]

    async def _fail_after_persistence(*_args, **_kwargs) -> set[str]:
        raise RuntimeError("embedding provider unavailable")

    cleanup = AsyncMock(return_value=SimpleNamespace(verified=True), side_effect=cleanup_error)
    monkeypatch.setattr(create_from_files, "validate_kb_config", _noop_async)
    monkeypatch.setattr(create_from_files, "validate_uploaded_files", _noop_async)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", _save_uploaded_files)
    monkeypatch.setattr(create_from_files, "create_kb_instance", lambda **_kwargs: _FakeKb())
    monkeypatch.setattr(create_from_files, "process_and_index_kb", _fail_after_persistence)
    monkeypatch.setattr(create_from_files, "delete_kb_resources_by_identity", cleanup, raising=False)

    with pytest.raises(HTTPException) as exc_info:
        await create_from_files.create_kb_from_files(
            request=_empty_request(),
            response=Response(),
            files=[UploadFile(file=io.BytesIO(b"source"), filename="source.txt")],
            archive=None,
            archive_bytes=None,
            name="failed-kb",
            description="Failed KB",
            tags="",
            group="Knowledge Bases",
            icon=None,
            icon_color=None,
            animation_type=None,
            chunk_size=1000,
            overlap_percentage=0.15,
            chunk_overlap=None,
            chunking_strategy=None,
            embedding_model=None,
            vector_db_type="pgvector",
            enable_llm_enrichment=False,
            enrichment_schema=None,
            chunk_context_model=None,
            reranker_model=None,
            multi_vector_fields=None,
            kb_metadata=None,
            default_title_alpha=None,
            default_field_alphas=None,
            current_user=authenticated_principal_fixture(
                user_id=canonical_test_user_id("auth0|test"),
                email="test@example.com",
                tenant_name="test",
                token_scopes=("agentflow:admin",),
            ),
        )

    assert exc_info.value.status_code == 500
    cleanup.assert_awaited_once_with(
        kb_id=_FakeKb.id,
        kb_name=_FakeKb.name,
        include_legacy_uploads=False,
    )


@pytest.mark.asyncio
async def test_create_from_files_returns_pollable_failure_after_durable_staging_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation
    from framework.services import s3_service

    operation_id = uuid.uuid5(uuid.NAMESPACE_URL, "test:kb-create:create-once")

    def _operation(status: str, *, diagnostic_ref: str | None = None) -> dict[str, object]:
        now = "2026-07-15T12:00:00Z"
        return {
            "id": str(operation_id),
            "name": "durable-kb",
            "source_type": "files",
            "status": status,
            "terminal_intent": "failed" if status != "staging" else None,
            "attempt": {
                "id": str(uuid.uuid4()),
                "number": 1,
                "stage": status,
                "progress_percent": 100 if status == "failed_clean" else 5,
            },
            "allowed_actions": ["dismiss"] if status == "failed_clean" else ["cancel"],
            "safe_error": (
                {
                    "category": "source_unavailable",
                    "message": "The source could not be read. Check access and retry.",
                    "diagnostic_ref": diagnostic_ref,
                }
                if diagnostic_ref
                else None
            ),
            "retention_expires_at": None,
            "version": 2,
            "created_at": now,
            "updated_at": now,
        }

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    async def _save_uploaded_files(_files: list[UploadFile], **_kwargs) -> list[str]:
        source = tmp_path / "saved.txt"
        source.write_text("durable source")
        return [str(source)]

    upload = AsyncMock(side_effect=RuntimeError("raw storage failure must not reach the response"))

    class _FailingS3Service:
        upload_file = upload

        async def validate_temporary_object_retention(self) -> None:
            return None

    captured: dict[str, object] = {}

    async def _begin_operation(**_kwargs) -> tuple[dict[str, object], bool]:
        return _operation("staging"), True

    async def _fail_operation(
        operation_id_arg: str,
        tenant_id: str,
        *,
        category: str,
        diagnostic_ref: str,
        retain_inputs: bool,
        **_kwargs,
    ) -> dict[str, object]:
        captured.update(
            operation_id=operation_id_arg,
            tenant_id=tenant_id,
            category=category,
            diagnostic_ref=diagnostic_ref,
            retain_inputs=retain_inputs,
        )
        return _operation("cleanup_pending", diagnostic_ref=diagnostic_ref)

    async def _compensate_operation(operation_id_arg: str, tenant_id: str) -> dict[str, object]:
        assert operation_id_arg == str(operation_id)
        assert tenant_id == "test"
        return _operation("failed_clean", diagnostic_ref=str(captured["diagnostic_ref"]))

    original_prepare = create_from_files._prepare_durable_source_manifests
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    monkeypatch.setattr(create_from_files, "validate_kb_config", _noop_async)
    monkeypatch.setattr(create_from_files, "validate_uploaded_files", _noop_async)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", _save_uploaded_files)
    monkeypatch.setattr(
        create_from_files,
        "_prepare_durable_source_manifests",
        lambda saved_files, *, source_type, operation_id, original_filenames: original_prepare(
            saved_files,
            source_type=source_type,
            operation_id=operation_id,
            original_filenames=original_filenames,
            staging_root=tmp_path / "staging",
        ),
    )
    monkeypatch.setattr(s3_service, "get_s3_service", lambda _tenant: _FailingS3Service())
    monkeypatch.setattr(creation, "begin_operation_with_status", _begin_operation)
    monkeypatch.setattr(creation, "claim_retained_input_upload", AsyncMock(return_value="lease-1"))
    monkeypatch.setattr(creation, "finish_retained_input_upload", AsyncMock(return_value=False))
    monkeypatch.setattr(creation, "fail_operation", _fail_operation)
    monkeypatch.setattr(creation, "compensate_operation", _compensate_operation)

    response = await create_from_files.create_kb_from_files(
        request=_empty_request(),
        response=Response(),
        files=[UploadFile(file=io.BytesIO(b"durable source"), filename="source.txt")],
        archive=None,
        archive_bytes=None,
        name="durable-kb",
        description="Durable KB",
        tags="",
        group="Knowledge Bases",
        icon=None,
        icon_color=None,
        animation_type=None,
        chunk_size=1000,
        overlap_percentage=0.15,
        chunk_overlap=None,
        chunking_strategy=None,
        embedding_model=None,
        vector_db_type="pgvector",
        enable_llm_enrichment=True,
        enrichment_schema=None,
        chunk_context_model=None,
        reranker_model=None,
        multi_vector_fields=None,
        kb_metadata=None,
        default_title_alpha=None,
        default_field_alphas=None,
        current_user=authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|test"),
            email="test@example.com",
            tenant_name="test",
            token_scopes=("agentflow:admin",),
        ),
        idempotency_key="create-once",
    )

    payload = json.loads(response.body)
    assert response.status_code == 202
    assert response.headers["location"] == f"/api/v1/knowledge-base-operations/{operation_id}"
    assert payload["status"] == "failed_clean"
    assert payload["safe_error"]["category"] == "source_unavailable"
    assert "raw storage failure" not in response.body.decode()
    upload.assert_awaited_once()
    assert captured == {
        "operation_id": str(operation_id),
        "tenant_id": "test",
        "category": "source_unavailable",
        "diagnostic_ref": payload["safe_error"]["diagnostic_ref"],
        "retain_inputs": False,
    }


@pytest.mark.asyncio
async def test_create_from_files_compensates_after_cancelled_staging_finalizes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import creation
    from framework.services import s3_service

    operation_id = uuid.uuid5(uuid.NAMESPACE_URL, "test:kb-create:cancel-during-staging")

    def _operation(status: str) -> dict[str, object]:
        now = "2026-07-15T12:00:00Z"
        return {
            "id": str(operation_id),
            "name": "cancelled-kb",
            "source_type": "files",
            "status": status,
            "terminal_intent": "cancelled" if status != "staging" else None,
            "attempt": {
                "id": str(uuid.uuid4()),
                "number": 1,
                "stage": status,
                "progress_percent": 100 if status == "failed_clean" else 5,
            },
            "allowed_actions": [],
            "safe_error": None,
            "retention_expires_at": None,
            "version": 2,
            "created_at": now,
            "updated_at": now,
        }

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    async def _save_uploaded_files(_files: list[UploadFile], **_kwargs) -> list[str]:
        source = tmp_path / "saved.txt"
        source.write_text("durable source")
        return [str(source)]

    class _SuccessfulS3Service:
        def __init__(self) -> None:
            self.retention_validated = False

        async def validate_temporary_object_retention(self) -> None:
            self.retention_validated = True

        async def upload_file(self, local_file_path: str, *parts: str, **_kwargs) -> str:
            return "/".join(parts)

    storage = _SuccessfulS3Service()
    compensate = AsyncMock(return_value=_operation("failed_clean"))
    original_prepare = create_from_files._prepare_durable_source_manifests
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    monkeypatch.setattr(create_from_files, "validate_kb_config", _noop_async)
    monkeypatch.setattr(create_from_files, "validate_uploaded_files", _noop_async)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", _save_uploaded_files)
    monkeypatch.setattr(
        create_from_files,
        "_prepare_durable_source_manifests",
        lambda saved_files, *, source_type, operation_id, original_filenames: original_prepare(
            saved_files,
            source_type=source_type,
            operation_id=operation_id,
            original_filenames=original_filenames,
            staging_root=tmp_path / "staging",
        ),
    )
    monkeypatch.setattr(s3_service, "get_s3_service", lambda _tenant: storage)
    monkeypatch.setattr(
        creation,
        "begin_operation_with_status",
        AsyncMock(return_value=(_operation("staging"), True)),
    )
    monkeypatch.setattr(creation, "claim_retained_input_upload", AsyncMock(return_value="lease-1"))
    monkeypatch.setattr(creation, "finish_retained_input_upload", AsyncMock(return_value=True))
    monkeypatch.setattr(
        creation,
        "finalize_staging_operation",
        AsyncMock(return_value=_operation("cleanup_pending")),
    )
    monkeypatch.setattr(creation, "compensate_operation", compensate)

    response = await create_from_files.create_kb_from_files(
        request=_empty_request(),
        response=Response(),
        files=[UploadFile(file=io.BytesIO(b"durable source"), filename="source.txt")],
        archive=None,
        archive_bytes=None,
        name="cancelled-kb",
        description="Cancelled KB",
        tags="",
        group="Knowledge Bases",
        icon=None,
        icon_color=None,
        animation_type=None,
        chunk_size=1000,
        overlap_percentage=0.15,
        chunk_overlap=None,
        chunking_strategy=None,
        embedding_model=None,
        vector_db_type="pgvector",
        enable_llm_enrichment=True,
        enrichment_schema=None,
        chunk_context_model=None,
        reranker_model=None,
        multi_vector_fields=None,
        kb_metadata=None,
        default_title_alpha=None,
        default_field_alphas=None,
        current_user=authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|test"),
            email="test@example.com",
            tenant_name="test",
            token_scopes=("agentflow:admin",),
        ),
        idempotency_key="cancel-during-staging",
    )

    assert storage.retention_validated

    payload = json.loads(response.body)
    assert payload["status"] == "failed_clean"
    compensate.assert_awaited_once_with(str(operation_id), "test")


@pytest.mark.asyncio
async def test_replay_after_publish_returns_name_conflict_not_operation_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Decided contract, pinned: once an operation publishes its KB, replaying
    the same Idempotency-Key hits name validation (400 "already exists") before
    operation dedupe. Idempotent replay is guaranteed only while the operation
    is in flight — the retry window the key exists for. If this ever changes,
    change it deliberately, not by reordering validation as a side effect."""
    from framework.knowledge import creation

    async def _name_taken(*_args, **kwargs) -> None:
        raise HTTPException(status_code=400, detail="Knowledge base 'hardening-kb' already exists")

    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    monkeypatch.setattr(create_from_files, "validate_kb_config", _name_taken)
    begin = AsyncMock()
    monkeypatch.setattr(creation, "begin_operation_with_status", begin)

    with pytest.raises(HTTPException) as exc_info:
        await _call_create_kb_from_files(idempotency_key="replay-after-publish")

    assert exc_info.value.status_code == 400
    assert "already exists" in exc_info.value.detail
    begin.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("operations_enabled", [False, True])
async def test_unavailable_image_default_rejects_before_staging_or_creation(monkeypatch, operations_enabled):
    from framework.knowledge import creation
    from framework.services.tenant_llm_service import TenantModelPolicyError

    reason = "No available vision model could be verified for image processing."
    select = AsyncMock(side_effect=TenantModelPolicyError(reason))
    save = AsyncMock()
    construct = AsyncMock()
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: operations_enabled)
    monkeypatch.setattr(create_from_files, "validate_kb_config", AsyncMock())
    monkeypatch.setattr(create_from_files, "validate_kb_embedding_model", AsyncMock())
    monkeypatch.setattr(create_from_files, "default_file_image_text_config", select)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", save)
    monkeypatch.setattr(create_from_files, "create_kb_instance", construct)
    with pytest.raises(HTTPException) as error:
        await _call_create_kb_from_files(
            idempotency_key="image-default-unavailable",
            files=[UploadFile(filename="source.pdf", file=io.BytesIO(b"pdf source"))],
        )
    assert error.value.status_code == 422
    assert error.value.detail == reason
    select.assert_awaited_once_with("test")
    save.assert_not_awaited()
    construct.assert_not_called()
