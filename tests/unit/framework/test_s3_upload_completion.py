"""S3 upload deadlines must preserve visibility into executor completion."""

import asyncio
import threading
from unittest.mock import Mock

import pytest

from agentflow_core.storage import s3_service as module
from agentflow_core.storage.s3_service import S3Service


async def test_file_upload_timeout_does_not_cancel_executor_completion(tmp_path) -> None:
    started = threading.Event()
    release = threading.Event()

    class _SlowClient:
        def upload_fileobj(self, *_args, **_kwargs) -> None:
            started.set()
            assert release.wait(timeout=5)

    source = tmp_path / "source.txt"
    source.write_text("durable source")
    service = S3Service("acme")
    service.s3_client = _SlowClient()

    pending = service.start_file_upload(str(source), "temp", "operation", "source.txt")
    await asyncio.to_thread(started.wait, 5)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await service.await_file_upload(pending)

    assert not pending.completion.done()
    release.set()
    await pending.completion
    assert pending.completion.done()


async def test_file_upload_cancellation_does_not_cancel_executor_completion(tmp_path) -> None:
    started = threading.Event()
    release = threading.Event()

    class _SlowClient:
        def upload_fileobj(self, *_args, **_kwargs) -> None:
            started.set()
            assert release.wait(timeout=5)

    source = tmp_path / "source.txt"
    source.write_text("durable source")
    service = S3Service("acme")
    service.s3_client = _SlowClient()

    pending = service.start_file_upload(str(source), "temp", "operation", "source.txt")
    await asyncio.to_thread(started.wait, 5)
    waiter = asyncio.create_task(service.await_file_upload(pending))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    assert not pending.completion.done()
    release.set()
    await pending.completion
    assert pending.completion.done()


async def test_regular_file_upload_observes_failure_after_timeout(tmp_path, monkeypatch) -> None:
    started = threading.Event()
    release = threading.Event()

    class _FailingSlowClient:
        def upload_fileobj(self, *_args, **_kwargs) -> None:
            started.set()
            assert release.wait(timeout=5)
            raise RuntimeError("late failure details")

    source = tmp_path / "source.txt"
    source.write_text("durable source")
    service = S3Service("acme")
    service.s3_client = _FailingSlowClient()
    logged = asyncio.Event()
    warning = Mock(side_effect=lambda _message, **_kwargs: logged.set())
    monkeypatch.setitem(module.DEFAULT_TIMEOUTS, "general", 0.01)
    monkeypatch.setattr(module.logger, "warning", warning)

    with pytest.raises(TimeoutError):
        await service.upload_file(str(source), "temp", "operation", "source.txt")
    await asyncio.to_thread(started.wait, 5)
    release.set()
    await asyncio.wait_for(logged.wait(), timeout=1)

    warning.assert_called_once()
    log_message = warning.call_args.args[0]
    assert "tenant=acme" in log_message
    assert "key=temp/operation/source.txt" in log_message
    assert "error_type=RuntimeError" in log_message
    assert "late failure details" not in log_message
    assert warning.call_args.kwargs == {"event": "s3.upload.failed_after_detach"}


async def test_regular_file_upload_observes_failure_after_cancellation(tmp_path, monkeypatch) -> None:
    started = threading.Event()
    release = threading.Event()

    class _FailingSlowClient:
        def upload_fileobj(self, *_args, **_kwargs) -> None:
            started.set()
            assert release.wait(timeout=5)
            raise RuntimeError("late failure details")

    source = tmp_path / "source.txt"
    source.write_text("durable source")
    service = S3Service("acme")
    service.s3_client = _FailingSlowClient()
    logged = asyncio.Event()
    warning = Mock(side_effect=lambda _message, **_kwargs: logged.set())
    monkeypatch.setattr(module.logger, "warning", warning)

    upload = asyncio.create_task(service.upload_file(str(source), "temp", "operation", "source.txt"))
    await asyncio.to_thread(started.wait, 5)
    upload.cancel()
    with pytest.raises(asyncio.CancelledError):
        await upload
    release.set()
    await asyncio.wait_for(logged.wait(), timeout=1)

    warning.assert_called_once()
    log_message = warning.call_args.args[0]
    assert "tenant=acme" in log_message
    assert "key=temp/operation/source.txt" in log_message
    assert "error_type=RuntimeError" in log_message
    assert "late failure details" not in log_message
    assert warning.call_args.kwargs == {"event": "s3.upload.failed_after_detach"}


async def test_regular_file_upload_still_returns_the_generated_key(tmp_path) -> None:
    class _Client:
        def upload_fileobj(self, *_args, **_kwargs) -> None:
            return None

    source = tmp_path / "source.txt"
    source.write_text("durable source")
    service = S3Service("acme")
    service.s3_client = _Client()

    assert await service.upload_file(str(source), "temp", "operation", "source.txt") == ("temp/operation/source.txt")
