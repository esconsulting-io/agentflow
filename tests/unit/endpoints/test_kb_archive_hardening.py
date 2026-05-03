from __future__ import annotations

from pathlib import Path
import zipfile

from fastapi import HTTPException
import pytest

from app.endpoints.knowledge_bases import create_from_files

pytestmark = [pytest.mark.unit]


def test_archive_validation_rejects_path_traversal(tmp_path: Path) -> None:
    archive_path = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("../escape.txt", "owned")

    with zipfile.ZipFile(archive_path, "r") as zf, pytest.raises(HTTPException) as exc_info:
        create_from_files._validate_archive(zf)

    assert exc_info.value.status_code == 400
    assert "Unsafe archive entry path" in exc_info.value.detail


def test_archive_validation_rejects_too_many_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(create_from_files, "MAX_ARCHIVE_ENTRIES", 1)
    archive_path = tmp_path / "many.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("a.txt", "a")
        zf.writestr("b.txt", "b")

    with zipfile.ZipFile(archive_path, "r") as zf, pytest.raises(HTTPException) as exc_info:
        create_from_files._validate_archive(zf)

    assert exc_info.value.status_code == 400
    assert "too many files" in exc_info.value.detail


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
