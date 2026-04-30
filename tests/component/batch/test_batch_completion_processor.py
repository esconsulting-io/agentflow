from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, call, patch

import pytest

from framework.batch.processor import process_batch_job
from framework.llm.task_executor import OperationConfig


@pytest.mark.asyncio
async def test_process_batch_job_persists_chunks_and_refreshes_processing_lease():
    request_payload = {
        "operation": "run",
        "items": [{"content": f"item {index}"} for index in range(101)],
        "max_concurrent": 1,
    }

    async def fake_execute_operation(
        config: OperationConfig,
        *,
        tenant_id: str | None,
        max_concurrent: int,
        cancellation_token: asyncio.Event,
    ) -> list[dict]:
        assert tenant_id == "tenant_a"
        assert max_concurrent == 1
        assert not cancellation_token.is_set()
        return [
            {
                "index": index,
                "success": True,
                "result": {"content": item.payload["content"]},
                "error": None,
            }
            for index, item in enumerate(config.items)
        ]

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch("framework.batch.processor.execute_operation", new=fake_execute_operation),
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)) as refresh_lease,
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor._deliver_batch_webhook", new=AsyncMock()),
    ):
        await process_batch_job("job_123", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    assert save_results.await_count == 2
    first_chunk = save_results.await_args_list[0].args[1]
    second_chunk = save_results.await_args_list[1].args[1]
    assert len(first_chunk) == 100
    assert len(second_chunk) == 1
    assert first_chunk[0]["index"] == 0
    assert second_chunk[0]["index"] == 100
    refresh_lease.assert_has_awaits([call("job_123"), call("job_123")])


async def _stub_execute_operation(
    config: OperationConfig,
    *,
    tenant_id: str | None,
    max_concurrent: int,
    cancellation_token: asyncio.Event,
) -> list[dict]:
    return [
        {"index": index, "success": True, "result": {"content": item.payload["content"]}, "error": None}
        for index, item in enumerate(config.items)
    ]


@pytest.mark.asyncio
async def test_process_batch_job_skips_completed_webhook_when_mark_completed_returns_false_and_not_cancelled():
    """If `mark_completed` can't advance the row (deleted or unexpected
    status) we must not lie to the webhook caller — no `completed`
    webhook should fire."""
    request_payload = {"operation": "run", "items": [{"content": "x"}], "max_concurrent": 1}
    deliver_webhook = AsyncMock()

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch("framework.batch.processor.execute_operation", new=_stub_execute_operation),
        patch("framework.batch.processor.save_results", new=AsyncMock()),
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=False)),
        patch("framework.batch.processor.get_status", new=AsyncMock(return_value={"status": "failed"})),
        patch("framework.batch.processor._deliver_batch_webhook", new=deliver_webhook),
    ):
        await process_batch_job("job_skip", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    deliver_webhook.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_batch_job_skips_completed_webhook_when_job_already_cancelled():
    """User-initiated cancellation racing the final chunk should still
    be silent — no `completed` webhook."""
    request_payload = {"operation": "run", "items": [{"content": "x"}], "max_concurrent": 1}
    deliver_webhook = AsyncMock()

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch("framework.batch.processor.execute_operation", new=_stub_execute_operation),
        patch("framework.batch.processor.save_results", new=AsyncMock()),
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=False)),
        patch("framework.batch.processor.get_status", new=AsyncMock(return_value={"status": "cancelled"})),
        patch("framework.batch.processor._deliver_batch_webhook", new=deliver_webhook),
    ):
        await process_batch_job("job_cancel", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    deliver_webhook.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_batch_job_aborts_chunk_after_per_chunk_timeout(monkeypatch):
    """If `execute_operation` hangs on a single chunk, the per-chunk
    `asyncio.wait_for` must fire so the worker thread doesn't block
    forever. The job is then marked failed with a descriptive timeout
    message — `str(asyncio.TimeoutError())` is the empty string, so
    the explicit handler is what makes the persisted error meaningful
    to operators."""
    request_payload = {"operation": "run", "items": [{"content": "x"}], "max_concurrent": 1}

    # Force an extremely short timeout so the test runs in milliseconds.
    monkeypatch.setattr("framework.batch.processor.BATCH_CHUNK_TIMEOUT_SECONDS", 0.05)

    async def _hang(*_args, **_kwargs):
        await asyncio.sleep(5)
        return []

    mark_failed_mock = AsyncMock(return_value=True)

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch("framework.batch.processor.execute_operation", new=_hang),
        patch("framework.batch.processor.save_results", new=AsyncMock()),
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_failed", new=mark_failed_mock),
        patch("framework.batch.processor._deliver_batch_webhook", new=AsyncMock()),
    ):
        await process_batch_job("job_hang", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    mark_failed_mock.assert_awaited_once()
    args, _ = mark_failed_mock.await_args
    assert args[0] == "job_hang"
    # `str(asyncio.TimeoutError())` is the empty string — without the
    # explicit handler, operators see a blank error column. Assert the
    # persisted message is non-empty and identifies the timeout cause.
    persisted_error = args[1]
    assert isinstance(persisted_error, str)
    assert persisted_error
    assert "timed out" in persisted_error.lower()


@pytest.mark.asyncio
async def test_process_batch_job_timeout_fires_failed_webhook(monkeypatch):
    """The explicit timeout handler must still emit the `failed`
    webhook so external systems learn about the chunk-level abort."""
    request_payload = {
        "operation": "run",
        "items": [{"content": "x"}],
        "max_concurrent": 1,
        "webhook_url": "https://example.test/hook",
    }

    monkeypatch.setattr("framework.batch.processor.BATCH_CHUNK_TIMEOUT_SECONDS", 0.05)

    async def _hang(*_args, **_kwargs):
        await asyncio.sleep(5)
        return []

    deliver_webhook = AsyncMock()

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch("framework.batch.processor.execute_operation", new=_hang),
        patch("framework.batch.processor.save_results", new=AsyncMock()),
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_failed", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor._deliver_batch_webhook", new=deliver_webhook),
    ):
        await process_batch_job("job_hang_webhook", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    deliver_webhook.assert_awaited_once()
    kwargs = deliver_webhook.await_args.kwargs
    assert kwargs["status"] == "failed"
    assert kwargs["job_id"] == "job_hang_webhook"
