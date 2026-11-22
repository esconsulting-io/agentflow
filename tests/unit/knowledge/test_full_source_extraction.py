from io import BytesIO
import os
from pathlib import Path

from fastapi import UploadFile
import pytest

from framework.knowledge.sources.file import extract_file_bytes
from framework.knowledge.upload_staging import UploadValidationError, validate_single_file

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("filename", ["legacy.doc", "legacy.ppt"])
@pytest.mark.asyncio
async def test_upload_rejects_legacy_office_formats_without_a_parser(filename: str) -> None:
    upload = UploadFile(filename=filename, file=BytesIO(b"legacy binary source"))

    with pytest.raises(UploadValidationError) as exc_info:
        await validate_single_file(upload)

    assert exc_info.value.status_code == 415


@pytest.mark.asyncio
async def test_structured_source_temp_file_is_removed_when_parser_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.knowledge import upload_staging
    from framework.knowledge.sources import file as file_source

    temp_path = tmp_path / "failed-source.pdf"

    async def _save_temp_file(_content: bytes, *, suffix: str, prefix: str) -> str:
        assert suffix == ".pdf"
        assert prefix == "kb_source_"
        temp_path.write_bytes(b"not a real PDF")
        return str(temp_path)

    async def _fail_parser(*_args, **_kwargs):
        raise RuntimeError("parser failed")

    monkeypatch.setattr(upload_staging, "save_temp_file", _save_temp_file)
    monkeypatch.setattr(file_source, "extract_file_document", _fail_parser)

    with pytest.raises(RuntimeError, match="parser failed"):
        await extract_file_bytes(b"not a real PDF", source_name="handbook.pdf")

    assert not temp_path.exists()


@pytest.mark.asyncio
async def test_temp_file_write_failure_closes_descriptor_and_removes_partial_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import tempfile

    from framework.knowledge import upload_staging

    temp_path = tmp_path / "partial-source.pdf"
    real_mkstemp = tempfile.mkstemp
    captured_fd: int | None = None

    def _mkstemp(*_args, **_kwargs) -> tuple[int, str]:
        nonlocal captured_fd
        captured_fd, created_path = real_mkstemp(dir=tmp_path)
        Path(created_path).replace(temp_path)
        return captured_fd, str(temp_path)

    async def _fail_before_write(*_args, **_kwargs):
        raise RuntimeError("worker unavailable")

    monkeypatch.setattr(tempfile, "mkstemp", _mkstemp)
    monkeypatch.setattr(upload_staging, "run_with_timeout", _fail_before_write)

    with pytest.raises(RuntimeError, match="worker unavailable"):
        await upload_staging.save_temp_file(b"source", suffix=".pdf")

    assert captured_fd is not None
    with pytest.raises(OSError):
        os.fstat(captured_fd)
    assert not temp_path.exists()
