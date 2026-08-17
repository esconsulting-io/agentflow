from io import BytesIO
from pathlib import Path
import tempfile
import zipfile

from fastapi import HTTPException, UploadFile
import pytest

from framework.knowledge.chunking import ChunkingOverrides
from framework.knowledge.sources.file import FileKnowledgeSource
from framework.utils.file_utils import cleanup_kb_data, save_uploaded_file, validate_single_file

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("extension", [".jpg", ".jpeg", ".png", ".webp", ".epub", ".msg", ".rtf"])
@pytest.mark.asyncio
async def test_upload_rejects_types_without_an_extraction_path(extension: str) -> None:
    upload = UploadFile(filename=f"source{extension}", file=BytesIO(b"\x89PNG binary payload"))

    with pytest.raises(HTTPException) as exc_info:
        await validate_single_file(upload)

    assert exc_info.value.status_code == 415


def test_source_zip_extraction_skips_unextractable_members(tmp_path: Path) -> None:
    archive_path = tmp_path / "mixed.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("chart.png", b"\x89PNG\r\n\x1a\nbinary")
        zf.writestr("notes.md", "# extractable")

    source = FileKnowledgeSource(
        paths=[str(archive_path)], chunking_overrides=ChunkingOverrides(chunk_size=1200, overlap=180)
    )
    expanded = source._extract_zip_files([str(archive_path)])

    assert [Path(entry.local_path).name for entry in expanded] == ["notes.md"]


@pytest.mark.asyncio
async def test_validate_single_file_sizes_spooled_upload_and_resets_pointer() -> None:
    payload = b"spooled upload payload"
    with tempfile.SpooledTemporaryFile() as spooled:
        spooled.write(payload)
        upload = UploadFile(filename="notes.txt", file=spooled)

        assert await validate_single_file(upload) == len(payload)
        assert upload.file.tell() == 0


@pytest.mark.asyncio
async def test_validate_single_file_sizes_file_handle_backed_upload(tmp_path: Path) -> None:
    source = tmp_path / "member.txt"
    payload = b"archive member payload"
    source.write_bytes(payload)

    with source.open("rb") as handle:
        upload = UploadFile(filename="member.txt", file=handle)

        assert await validate_single_file(upload) == len(payload)
        assert upload.file.tell() == 0


@pytest.mark.asyncio
async def test_validate_then_save_round_trips_exact_bytes(tmp_path: Path) -> None:
    payload = b"x" * (2 * 1024 * 1024 + 17)
    upload = UploadFile(filename="large.txt", file=BytesIO(payload))
    kb_dir = tmp_path / "kb-a"
    kb_dir.mkdir()

    await validate_single_file(upload)
    saved_path = await save_uploaded_file(upload, kb_dir)

    assert saved_path.read_bytes() == payload


@pytest.mark.asyncio
async def test_cleanup_kb_data_removes_local_upload_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    kb_dir = tmp_path / "uploads" / "knowledge_bases" / "kb-a"
    kb_dir.mkdir(parents=True)
    (kb_dir / "doc.txt").write_text("content")

    await cleanup_kb_data("kb-a")

    assert not kb_dir.exists()
