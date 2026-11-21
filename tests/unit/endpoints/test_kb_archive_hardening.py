from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import zipfile

from fastapi import HTTPException, Request, UploadFile
import pytest

from app.endpoints.knowledge_bases import create_from_files
from framework.knowledge.upload_staging import ZipExtractionError, safe_extract_zip
from tests.fixtures.knowledge_base_detail import knowledge_base_detail_fixture
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit]


def _empty_request() -> Request:
    return Request({"type": "http", "headers": []})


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
    }
    kwargs.update(overrides)
    return await create_from_files.create_kb_from_files(**kwargs)


def _patch_inline_creation_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[dict[str, object]]:
    """Stub the creation chain so an accepted request would succeed."""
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
    validated: list[tuple[str | None, str | None]] = []
    validation_order: list[str] = []

    async def _validate_config(**_kwargs) -> None:
        validation_order.append("config")

    async def _validate_embedding_model(model: str | None, tenant_id: str | None) -> None:
        validation_order.append("embedding")
        validated.append((model, tenant_id))

    monkeypatch.chdir(tmp_path)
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
async def test_unavailable_image_default_rejects_before_staging_or_creation(monkeypatch):
    from framework.services.tenant_llm_service import TenantModelPolicyError

    reason = "No available vision model could be verified for image processing."
    select = AsyncMock(side_effect=TenantModelPolicyError(reason))
    save = AsyncMock()
    construct = AsyncMock()
    monkeypatch.setattr(create_from_files, "validate_kb_config", AsyncMock())
    monkeypatch.setattr(create_from_files, "validate_kb_embedding_model", AsyncMock())
    monkeypatch.setattr(create_from_files, "default_file_image_text_config", select)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", save)
    monkeypatch.setattr(create_from_files, "create_kb_instance", construct)
    with pytest.raises(HTTPException) as error:
        await _call_create_kb_from_files(
            files=[UploadFile(filename="source.pdf", file=io.BytesIO(b"pdf source"))],
        )
    assert error.value.status_code == 422
    assert error.value.detail == reason
    select.assert_awaited_once_with("test")
    save.assert_not_awaited()
    construct.assert_not_called()
