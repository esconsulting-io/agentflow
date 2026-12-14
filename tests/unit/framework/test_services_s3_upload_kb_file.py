"""``upload_kb_file`` returns the bare s3_key and performs no post-upload metadata HEAD."""

import asyncio
import contextlib
from pathlib import Path
import threading
from unittest.mock import AsyncMock, Mock

import pytest

from framework.services import s3_service as lifecycle
from framework.storage import s3_service as module


async def test_tenant_bucket_lifecycle_uses_the_extension_storage_factory(monkeypatch):
    assert lifecycle.S3Service is module.S3Service
    assert lifecycle.get_s3_service is module.get_s3_service
    service = Mock(bucket_name="acme-bucket")
    service.ensure_bucket_provisioned = AsyncMock(return_value=True)
    service.delete_bucket_and_all_objects = AsyncMock(return_value=False)
    factory = Mock(return_value=service)
    monkeypatch.setattr(lifecycle, "get_s3_service", factory)

    assert await lifecycle.provision_s3_bucket("acme") == ("acme-bucket", True)
    assert await lifecycle.deprovision_s3_bucket("acme") == ("acme-bucket", False)
    assert factory.call_count == 2
    factory.assert_called_with("acme")
    service.ensure_bucket_provisioned.assert_awaited_once_with()
    service.delete_bucket_and_all_objects.assert_awaited_once_with()


@pytest.fixture(autouse=True)
def storage_control_plane(monkeypatch):
    # This layer proves executor cancellation; real intent persistence is covered with PostgreSQL.
    monkeypatch.setattr("framework.storage.s3_service.begin_kb_storage_write", AsyncMock(return_value=None))


@pytest.mark.parametrize("original_filename", [None, "_Supplier résumé [final].txt"])
async def test_upload_kb_file_returns_bare_key_without_metadata_head(original_filename) -> None:
    service = module.S3Service("acme")
    pending = object()
    service.start_file_upload = Mock(return_value=pending)
    service.await_file_upload = AsyncMock(return_value="knowledge_bases/kb-1/source.txt")
    service.get_file_metadata = AsyncMock()

    result = await service.upload_kb_file("kb-1", "/tmp/source.txt", original_filename=original_filename)

    assert result == "knowledge_bases/kb-1/source.txt"
    service.start_file_upload.assert_called_once_with(
        "/tmp/source.txt",
        "knowledge_bases",
        "kb-1",
        "source.txt",
        metadata={"kb_id": "kb-1", **({"original_filename": original_filename} if original_filename else {})},
        expected_kb_created_at=None,
    )
    service.await_file_upload.assert_awaited_once_with(pending)
    service.get_file_metadata.assert_not_called()


@pytest.mark.parametrize("interruption", ["cancel", "timeout"])
@pytest.mark.parametrize("writer", ["file", "bytes", "immutable", "download"])
async def test_storage_writer_cannot_return_to_cleanup_while_executor_can_still_write(
    tmp_path, monkeypatch, interruption, writer
):
    started = threading.Event()
    release = threading.Event()
    stored = {}
    download_paths = []

    class StorageClient:
        def put_object(self, *, Bucket, Key, Body, **_kwargs):
            started.set()
            assert release.wait(timeout=5)
            stored[Key] = Body

        def upload_fileobj(self, file, _bucket, key, **_kwargs):
            started.set()
            assert release.wait(timeout=5)
            stored[key] = file.read()

        def download_file(self, _bucket, _key, target):
            download_paths.append(Path(target))
            started.set()
            assert release.wait(timeout=5)
            Path(target).write_bytes(b"Supplier evidence")

    source = tmp_path / "source.txt"
    source.write_bytes(b"Supplier evidence")
    service = module.S3Service("acme")
    service.s3_client = StorageClient()
    if interruption == "timeout":
        monkeypatch.setitem(module.DEFAULT_TIMEOUTS, "general", 0.01)
    if writer == "file":
        work = service.upload_kb_file("kb-1", str(source))
    elif writer == "bytes":
        work = service.upload_bytes(source.read_bytes(), "knowledge_bases", "kb-1", "source.txt")
    elif writer == "immutable":
        work = service.upload_bytes_if_absent(
            source.read_bytes(), "knowledge_bases/kb-1/source.txt", content_type="text/plain"
        )
    else:
        work = service.download_file("knowledge_bases/kb-1/source.txt")
    transfer = asyncio.create_task(work)
    try:
        assert await asyncio.to_thread(started.wait, 5)
        if interruption == "cancel":
            transfer.cancel()
        done, _pending = await asyncio.wait({transfer}, timeout=0.05)
        assert done == set()
        assert stored == {}
        assert source.exists()
        release.set()
        with pytest.raises(asyncio.CancelledError if interruption == "cancel" else TimeoutError):
            await transfer
        if writer == "download":
            assert len(download_paths) == 1
            assert download_paths[0].exists() is False
            assert stored == {}
        else:
            assert stored == {"knowledge_bases/kb-1/source.txt": b"Supplier evidence"}
    finally:
        release.set()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await transfer
