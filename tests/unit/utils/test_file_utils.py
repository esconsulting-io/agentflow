import asyncio
from io import BytesIO
import json
from pathlib import Path
import tempfile
import zipfile

from fastapi import UploadFile
import pytest

from agentflow_core.knowledge.chunking import ChunkingOverrides
from agentflow_core.knowledge.sources.file import FileKnowledgeSource
from agentflow_core.knowledge.upload_staging import (
    UploadValidationError,
    _save_uploaded_file,
    cleanup_kb_data,
    cleanup_legacy_kb_source_paths,
    resolve_kb_upload_dir,
    validate_single_file,
)
from agentflow_core.knowledge_errors import ZipExtractionError
from tests.fixtures.knowledge_bases import make_knowledge_base


@pytest.mark.parametrize("extension", [".jpg", ".jpeg", ".png", ".webp", ".epub", ".msg", ".rtf", ".ppt"])
async def test_upload_rejects_types_without_an_extraction_path(extension: str) -> None:
    upload = UploadFile(filename=f"source{extension}", file=BytesIO(b"\x89PNG binary payload"))

    with pytest.raises(UploadValidationError) as exc_info:
        await validate_single_file(upload)

    assert exc_info.value.status_code == 415


@pytest.mark.parametrize("filename", ["a" * 252 + ".txt", "report\x00.txt", "report\n.txt", "report\x7f.txt"])
async def test_upload_rejects_names_that_cannot_enter_exact_source_custody(filename):
    upload = UploadFile(filename=filename, file=BytesIO(b"Supplier evidence"))
    with pytest.raises(UploadValidationError) as exc_info:
        await validate_single_file(upload)
    assert exc_info.value.status_code == 400


async def test_source_zip_extraction_skips_unextractable_members(tmp_path: Path) -> None:
    archive_path = tmp_path / "mixed.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("chart.png", b"\x89PNG\r\n\x1a\nbinary")
        zf.writestr("notes.md", "# extractable")

    source = FileKnowledgeSource(
        paths=[str(archive_path)], chunking_overrides=ChunkingOverrides(chunk_size=1200, overlap=180)
    )
    expanded = await source._extract_zip_files([str(archive_path)])

    assert [Path(entry.local_path).name for entry in expanded] == ["notes.md"]
    assert expanded[0].source_file == f"{archive_path}!/notes.md"
    assert Path(expanded[0].local_path).read_text() == "# extractable"
    repeated = await source._extract_zip_files([str(archive_path)])
    extracted_paths = [Path(entry.local_path) for entry in [*expanded, *repeated]]
    assert all(path.read_text() == "# extractable" for path in extracted_paths)
    kb = make_knowledge_base(source_paths=[str(archive_path)])
    kb._source = source
    await kb.close()
    assert all(not path.exists() for path in extracted_paths)
    assert source._temp_dirs == []
    assert archive_path.exists()
    await kb.close()
    # A mistaken ordinary text upload retains the archive error's public type/detail/status across the worker.
    from agentflow_core.document_parsing.native_parser import extract_native_source_zip

    not_archive = tmp_path / "not-archive.zip"
    not_archive.write_text("This is an ordinary text file.")
    with pytest.raises(ZipExtractionError, match="^Invalid zip archive$") as failed:
        await extract_native_source_zip(str(not_archive), allowed_extensions={".md"})
    assert failed.value.status_code == 400


async def test_cancelled_source_zip_removes_partial_outputs_while_source_remains_live(tmp_path, monkeypatch):
    archive_path = tmp_path / "notes.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("notes.md", "# Authored evidence")
    source = FileKnowledgeSource(
        paths=[str(archive_path)], chunking_overrides=ChunkingOverrides(chunk_size=1200, overlap=180)
    )
    started = asyncio.Event()
    directories = []

    async def pending_worker(_process, payload, **_limits):
        # The parser worker has started and is still extracting: it has written part of the archive.
        request = json.loads(payload)
        assert request["reader"] == "source_zip" and request["path"] == str(archive_path)
        directory = Path(request["options"]["extract_dir"])
        directories.append(directory)
        (directory / "partial.md").write_text("Partial unpublished evidence")
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("agentflow_core.document_parsing.native_parser.communicate_bounded", pending_worker)
    task = asyncio.create_task(source._extract_zip_files(source.paths))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(directories) == 1 and not directories[0].exists()
    assert source._temp_dirs == []
    assert archive_path.exists()


async def test_validate_single_file_sizes_spooled_upload_and_resets_pointer() -> None:
    payload = b"spooled upload payload"
    with tempfile.SpooledTemporaryFile() as spooled:
        spooled.write(payload)
        upload = UploadFile(filename="notes.txt", file=spooled)

        assert await validate_single_file(upload) == len(payload)
        assert upload.file.tell() == 0


async def test_validate_single_file_sizes_file_handle_backed_upload(tmp_path: Path) -> None:
    source = tmp_path / "member.txt"
    payload = b"archive member payload"
    source.write_bytes(payload)

    with source.open("rb") as handle:
        upload = UploadFile(filename="member.txt", file=handle)

        assert await validate_single_file(upload) == len(payload)
        assert upload.file.tell() == 0


@pytest.mark.parametrize("filename", ["large.txt", "a" * 251 + ".txt", "résumé_" * 35 + ".txt"])
async def test_validate_then_save_round_trips_exact_bytes(tmp_path: Path, filename: str) -> None:
    payload = b"x" * (2 * 1024 * 1024 + 17)
    upload = UploadFile(filename=filename, file=BytesIO(payload))
    kb_dir = tmp_path / "kb-a"
    kb_dir.mkdir()

    await validate_single_file(upload)
    saved_path = await _save_uploaded_file(upload, kb_dir)

    assert saved_path.read_bytes() == payload
    assert saved_path.suffix == ".txt"


async def test_cleanup_kb_data_removes_local_upload_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    kb_id = "11111111-1111-1111-1111-111111111111"
    kb_dir = resolve_kb_upload_dir(tenant="tenant-a", kb_id=kb_id)
    kb_dir.mkdir(parents=True)
    (kb_dir / "doc.txt").write_text("content")

    await cleanup_kb_data(tenant="tenant-a", kb_id=kb_id)

    assert not kb_dir.exists()


def test_upload_directories_are_partitioned_by_tenant_and_stable_kb_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    kb_id = "11111111-1111-1111-1111-111111111111"

    tenant_a = resolve_kb_upload_dir(tenant="tenant-a", kb_id=kb_id)
    tenant_b = resolve_kb_upload_dir(tenant="tenant-b", kb_id=kb_id)

    assert tenant_a != tenant_b
    assert tenant_a.name == kb_id
    assert tenant_b.name == kb_id
    assert resolve_kb_upload_dir(tenant=" Tenant-A ", kb_id=kb_id) == tenant_a


def test_legacy_cleanup_removes_only_tracked_files_from_shared_name_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    legacy_dir = tmp_path / "uploads" / "knowledge_bases" / "Contracts"
    legacy_dir.mkdir(parents=True)
    owned = legacy_dir / "owned.pdf"
    foreign = legacy_dir / "foreign.pdf"
    owned.write_bytes(b"owned")
    foreign.write_bytes(b"foreign")

    assert cleanup_legacy_kb_source_paths(kb_name="Contracts", source_paths=[str(owned)]) is False

    assert not owned.exists()
    assert foreign.read_bytes() == b"foreign"


def test_legacy_cleanup_never_follows_symlinks_or_outside_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    legacy_dir = tmp_path / "uploads" / "knowledge_bases" / "Contracts"
    legacy_dir.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("foreign")
    symlink = legacy_dir / "linked.txt"
    symlink.symlink_to(outside)

    assert cleanup_legacy_kb_source_paths(
        kb_name="Contracts",
        source_paths=[str(symlink), str(outside)],
    )

    assert outside.read_text() == "foreign"
    assert symlink.is_symlink()


def test_legacy_cleanup_reports_failed_tracked_unlink(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    legacy_dir = tmp_path / "uploads" / "knowledge_bases" / "Contracts"
    legacy_dir.mkdir(parents=True)
    owned = legacy_dir / "owned.pdf"
    owned.write_bytes(b"owned")
    monkeypatch.setattr(Path, "unlink", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("denied")))

    assert not cleanup_legacy_kb_source_paths(kb_name="Contracts", source_paths=[str(owned)])
    assert owned.exists()


def test_legacy_cleanup_treats_uncreatable_legacy_name_as_absent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)

    assert cleanup_legacy_kb_source_paths(kb_name="../escape", source_paths=[]) is True
