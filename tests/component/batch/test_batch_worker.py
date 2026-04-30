from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from framework.workers.batch_worker import BatchJobWorker


@pytest.mark.asyncio
async def test_batch_worker_polls_pending_jobs_with_tenant_scope():
    worker = BatchJobWorker(tenant="tenant_a")

    with (
        patch(
            "framework.workers.batch_worker.recover_stale_batch_jobs",
            new=AsyncMock(return_value=0),
        ) as recover_batch_mock,
        patch(
            "framework.workers.batch_worker.recover_stale_async_jobs",
            new=AsyncMock(return_value=0),
        ) as recover_async_mock,
        patch(
            "framework.workers.batch_worker.get_pending_jobs",
            new=AsyncMock(return_value=[]),
        ) as get_pending_jobs_mock,
    ):
        await worker.poll()

    recover_batch_mock.assert_awaited_once_with(tenant_id="tenant_a")
    recover_async_mock.assert_awaited_once_with(tenant_id="tenant_a")
    get_pending_jobs_mock.assert_awaited_once_with(tenant_id="tenant_a")


@pytest.mark.asyncio
async def test_batch_worker_marks_failed_when_dispatch_raises():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "job_123",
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


@pytest.mark.asyncio
async def test_batch_worker_processes_completion_jobs_without_hard_timeout():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "job_123",
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"operation": "run", "items": [{"content": "hello"}]},
        "metadata": {"operation": "run"},
    }

    with (
        patch(
            "framework.workers.batch_worker.process_batch_job",
            new=AsyncMock(return_value=None),
        ) as process_batch_mock,
        patch(
            "framework.workers.batch_worker.asyncio.wait_for",
            new=AsyncMock(side_effect=AssertionError("regular batch jobs should not be wait_for wrapped")),
        ) as wait_for_mock,
    ):
        await worker._process_job(job)

    process_batch_mock.assert_awaited_once_with(
        job_id="job_123",
        request_payload={"operation": "run", "items": [{"content": "hello"}]},
        tenant_id="tenant_a",
        user_id="auth0|user_123",
    )
    wait_for_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_worker_dispatches_async_jobs_to_async_processor():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "job_async_123",
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"tool_name": "search_web"},
        "metadata": {"operation": "tool_async"},
    }

    with (
        patch(
            "framework.workers.batch_worker.process_async_job",
            new=AsyncMock(return_value=None),
        ) as process_async_mock,
        patch(
            "framework.workers.batch_worker.process_batch_job",
            new=AsyncMock(return_value=None),
        ) as process_batch_mock,
    ):
        await worker._process_job(job)
        # process_async_job is dispatched via asyncio.create_task (fire-and-forget),
        # so we need to let the event loop run the task before asserting.
        await asyncio.sleep(0)

    process_async_mock.assert_awaited_once_with(
        job_id="job_async_123",
        request_payload={"tool_name": "search_web", "operation": "tool_async"},
        tenant_id="tenant_a",
        user_id="auth0|user_123",
    )
    process_batch_mock.assert_not_awaited()
