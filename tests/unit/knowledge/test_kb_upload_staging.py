import io
from pathlib import Path

from fastapi import UploadFile
import pytest

from framework.knowledge.upload_staging import resolve_kb_upload_dir

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_KB_ID = "11111111-1111-1111-1111-111111111111"


@pytest.mark.asyncio
async def test_save_uploaded_files_confines_untrusted_filename_to_kb_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.chdir(tmp_path)

    from framework.knowledge import upload_staging

    paths = await upload_staging.save_uploaded_files(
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
async def test_failed_upload_staging_cleans_partial_batch_and_preserves_existing_inputs(tmp_path, monkeypatch):
    from framework.knowledge import upload_staging

    monkeypatch.chdir(tmp_path)
    directory = resolve_kb_upload_dir(tenant="test", kb_id=_KB_ID)
    directory.mkdir(parents=True)
    retained = directory / "retained.txt"
    retained.write_bytes(b"Existing input")
    copy = upload_staging.shutil.copyfileobj
    copied = 0

    def fail_second_copy(source, destination, length):
        nonlocal copied
        copied += 1
        if copied == 2:
            destination.write(b"Incomplete upload")
            raise OSError("Disk write failed")
        copy(source, destination, length)

    monkeypatch.setattr(upload_staging.shutil, "copyfileobj", fail_second_copy)
    with pytest.raises(OSError, match="Disk write failed"):
        await upload_staging.save_uploaded_files(
            [
                UploadFile(file=io.BytesIO(b"first"), filename="first.txt"),
                UploadFile(file=io.BytesIO(b"second"), filename="second.txt"),
            ],
            tenant="test",
            kb_id=_KB_ID,
        )
    assert list(directory.iterdir()) == [retained]
    assert retained.read_bytes() == b"Existing input"


@pytest.mark.asyncio
@pytest.mark.parametrize(("prefix", "suffix"), [("../escape_", ".txt"), ("kb_", "/escape.txt")])
async def test_save_temp_file_rejects_path_components(prefix: str, suffix: str) -> None:
    from framework.knowledge.upload_staging import save_temp_file

    with pytest.raises(ValueError, match="must be a single path segment"):
        await save_temp_file(b"content", prefix=prefix, suffix=suffix)
