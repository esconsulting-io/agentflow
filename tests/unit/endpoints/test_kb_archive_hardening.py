from __future__ import annotations

import io
from pathlib import Path
import zipfile

from fastapi import HTTPException, UploadFile
import pytest

from app.endpoints.knowledge_bases import create_from_files
from framework.utils.file_utils import ZipExtractionError, safe_extract_zip
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit]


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

    async def _save_uploaded_files(all_files: list[UploadFile], _name: str) -> list[str]:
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

    async def _process_and_index_kb(*_args, **_kwargs) -> dict[str, object]:
        archive_file = captured["archive_file"]
        extract_dir = captured["extract_dir"]
        assert archive_file.closed
        assert isinstance(extract_dir, Path)
        assert not extract_dir.exists()
        return {"files_uploaded": 1, "status": "completed"}

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(create_from_files, "validate_kb_config", _validate_kb_config)
    monkeypatch.setattr(create_from_files, "save_uploaded_files", _save_uploaded_files)
    monkeypatch.setattr(create_from_files, "create_kb_instance", _create_kb_instance)
    monkeypatch.setattr(create_from_files, "process_and_index_kb", _process_and_index_kb)
    monkeypatch.setattr(create_from_files, "register_kb_in_registry", _noop_async)
    monkeypatch.setattr(create_from_files, "assign_kb_to_main_agent", _noop_async)

    response = await create_from_files.create_kb_from_files(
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
            user_id=canonical_test_user_id("auth0|test"), email="test@example.com", tenant_name="test"
        ),
    )

    assert response["status"] == "completed"
