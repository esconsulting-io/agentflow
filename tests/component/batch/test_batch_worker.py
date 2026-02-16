from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from framework.workers.batch_worker import BatchJobWorker


@pytest.mark.asyncio
async def test_batch_worker_polls_pending_jobs_with_tenant_scope():
    worker = BatchJobWorker(tenant="tenant_a")

    with patch(
        "framework.workers.batch_worker.get_pending_jobs",
        new=AsyncMock(return_value=[]),
    ) as get_pending_jobs_mock:
        await worker.poll()

    get_pending_jobs_mock.assert_awaited_once_with(tenant_id="tenant_a")


@pytest.mark.asyncio
async def test_batch_worker_marks_failed_when_dispatch_raises():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "job_id": "job_123",
        "request_payload": {"operation": "classify"},
        "metadata": {"operation": "classify"},
    }

    with (
        patch(
            "framework.workers.batch_worker.process_batch_job",
            new=AsyncMock(side_effect=RuntimeError("dispatch failed")),
        ),
        patch(
            "framework.workers.batch_worker.mark_failed",
            new=AsyncMock(side_effect=[False, True]),
        ) as mark_failed_mock,
        patch(
            "framework.workers.batch_worker.mark_processing",
            new=AsyncMock(return_value=True),
        ) as mark_processing_mock,
    ):
        await worker._process_job(job)

    assert mark_failed_mock.await_count == 2
    mark_failed_mock.assert_any_await("job_123", "dispatch failed")
    mark_processing_mock.assert_awaited_once_with("job_123")
