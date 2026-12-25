from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from agentflow_core.artifacts.follow_up import ARTIFACT_ACTION_FOLLOW_UP_OPERATION
from agentflow_core.budget import tenant_budget_context
from agentflow_core.workers.batch_capacity import (
    BatchJobBackgroundCapacity,
    batch_worker_background_capacity_limit,
    get_batch_job_background_capacity,
)
from agentflow_core.workers.batch_worker import BatchJobWorker
from tests.fixtures.process_settings import configure_process_settings


def _async_job(job_id: str) -> dict[str, object]:
    return {
        "id": job_id,
        "claim_generation": 0,
        "created_by_user_id": f"auth0|{uuid4()}",
        "request_payload": {"tool_name": "search_web"},
        "metadata": {"operation": "tool_async"},
    }


def test_existing_background_task_setting_now_defines_process_capacity(monkeypatch):
    configure_process_settings(monkeypatch, BATCH_WORKER_MAX_BACKGROUND_TASKS="7")

    assert batch_worker_background_capacity_limit() == 7
    get_batch_job_background_capacity.cache_clear()
    try:
        assert get_batch_job_background_capacity().limit == 7
    finally:
        get_batch_job_background_capacity.cache_clear()


def test_busy_tenant_leaves_capacity_for_other_tenants(monkeypatch):
    configure_process_settings(monkeypatch, BATCH_WORKER_MAX_BACKGROUND_TASKS="2")
    configure_process_settings(monkeypatch, BATCH_WORKER_MAX_BACKGROUND_TASKS_PER_TENANT="1")
    get_batch_job_background_capacity.cache_clear()
    try:
        capacity = get_batch_job_background_capacity()
        first = capacity.try_acquire(tenant="busy", operation="evaluation_run")
        assert first
        assert capacity.try_acquire(tenant="busy", operation="kb_reindex") is None
        assert capacity.try_acquire(tenant="other", operation="goal_check_now")
        first.release()
        assert capacity.try_acquire(tenant="busy", operation="kb_reindex")
    finally:
        get_batch_job_background_capacity.cache_clear()


@pytest.mark.parametrize("value", ["invalid", "0", "-1"])
def test_background_capacity_rejects_invalid_setting(monkeypatch, value):

    with pytest.raises(ValueError, match="BATCH_WORKER_MAX_BACKGROUND_TASKS"):
        configure_process_settings(monkeypatch, BATCH_WORKER_MAX_BACKGROUND_TASKS=value)


@pytest.mark.parametrize(
    ("operation", "request_payload"),
    [
        ("kb_ingest", {}),
        ("kb_refresh", {}),
        ("kb_reindex", {}),
        ("system_kb_reindex", {}),
        ("tool_async", {"tool_name": "search_web"}),
        (ARTIFACT_ACTION_FOLLOW_UP_OPERATION, {"conversation_id": "conversation"}),
    ],
)
async def test_every_detached_operation_respects_shared_capacity(
    operation: str,
    request_payload: dict[str, object],
):
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    existing_lease = capacity.try_acquire(tenant="tenant_b", operation="tool_async")
    assert existing_lease is not None
    job_id = f"job_{uuid4()}"
    job = {
        "id": job_id,
        "claim_generation": 0,
        "created_by_user_id": f"auth0|{uuid4()}",
        "request_payload": request_payload,
        "metadata": {
            "operation": operation,
            "budget_context": tenant_budget_context("tenant_a").model_dump(mode="json", by_alias=True),
        },
    }

    await worker._process_job(job)

    assert capacity.active_count == 1
    assert worker._async_job_tasks == {}
    assert capacity.waiting_tenants() == ("tenant_a",)
    existing_lease.release()


async def test_shared_capacity_never_over_admits_across_tenant_workers():
    capacity = BatchJobBackgroundCapacity(2)
    worker_a = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    worker_b = BatchJobWorker(tenant="tenant_b", background_capacity=capacity)
    gates: dict[str, asyncio.Event] = {}
    started: list[str] = []

    async def hold_job(*, job_id: str, **_kwargs: object) -> None:
        started.append(job_id)
        gate = gates.setdefault(job_id, asyncio.Event())
        await gate.wait()

    job_a1 = f"job_{uuid4()}"
    job_a2 = f"job_{uuid4()}"
    job_b1 = f"job_{uuid4()}"
    with patch("agentflow_core.workers.batch_worker.process_async_job", new=hold_job):
        await worker_a._process_job(_async_job(job_a1))
        await worker_a._process_job(_async_job(job_a2))
        await worker_b._process_job(_async_job(job_b1))
        await asyncio.sleep(0)

        assert capacity.active_count == 2
        assert capacity.active_for_tenant("tenant_a") == 2
        assert capacity.active_for_tenant("tenant_b") == 0
        assert set(started) == {job_a1, job_a2}
        assert job_b1 not in worker_b._async_job_tasks

        gates[job_a1].set()
        await worker_a._async_job_tasks[job_a1]
        await asyncio.sleep(0)
        await worker_b._process_job(_async_job(job_b1))
        await asyncio.sleep(0)

        assert capacity.active_count == 2
        assert capacity.active_for_tenant("tenant_a") == 1
        assert capacity.active_for_tenant("tenant_b") == 1
        assert job_b1 in started

        await asyncio.gather(worker_a.shutdown_background_tasks(), worker_b.shutdown_background_tasks())

    assert capacity.active_count == 0


async def test_capacity_contention_rotates_forward_progress_between_tenants():
    capacity = BatchJobBackgroundCapacity(1)
    worker_a = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    worker_b = BatchJobWorker(tenant="tenant_b", background_capacity=capacity)
    gates: dict[str, asyncio.Event] = {}
    started: list[str] = []

    async def hold_job(*, job_id: str, **_kwargs: object) -> None:
        started.append(job_id)
        gate = gates.setdefault(job_id, asyncio.Event())
        await gate.wait()

    job_a1 = f"job_{uuid4()}"
    job_a2 = f"job_{uuid4()}"
    job_b1 = f"job_{uuid4()}"
    with patch("agentflow_core.workers.batch_worker.process_async_job", new=hold_job):
        await worker_a._process_job(_async_job(job_a1))
        await asyncio.sleep(0)
        await worker_b._process_job(_async_job(job_b1))
        await worker_a._process_job(_async_job(job_a2))
        assert capacity.waiting_tenants() == ("tenant_b", "tenant_a")

        gates[job_a1].set()
        await worker_a._async_job_tasks[job_a1]
        await asyncio.sleep(0)

        await worker_a._process_job(_async_job(job_a2))
        assert job_a2 not in worker_a._async_job_tasks
        await worker_b._process_job(_async_job(job_b1))
        await asyncio.sleep(0)
        assert started == [job_a1, job_b1]

        gates[job_b1].set()
        await worker_b._async_job_tasks[job_b1]
        await asyncio.sleep(0)
        await worker_a._process_job(_async_job(job_a2))
        await asyncio.sleep(0)
        assert started == [job_a1, job_b1, job_a2]

        gates[job_a2].set()
        await worker_a._async_job_tasks[job_a2]
        await asyncio.sleep(0)

    assert capacity.active_count == 0


async def test_capacity_releases_when_durable_job_is_no_longer_claimable():
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    job_id = f"job_{uuid4()}"

    with patch(
        "agentflow_core.workers.agent_jobs.get_status",
        new=AsyncMock(return_value={"id": job_id, "status": "processing"}),
    ):
        await worker._process_job(_async_job(job_id))
        assert capacity.active_count == 1
        await worker._async_job_tasks[job_id]
        await asyncio.sleep(0)

    assert capacity.active_count == 0


async def test_capacity_releases_when_task_creation_fails():
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    job_id = f"job_{uuid4()}"

    with (
        patch("agentflow_core.workers.batch_worker.process_async_job", new=AsyncMock(return_value=None)),
        patch("agentflow_core.workers.batch_worker.asyncio.create_task", side_effect=RuntimeError("loop closed")),
        pytest.raises(RuntimeError, match="loop closed"),
    ):
        await worker._process_job(_async_job(job_id))

    assert capacity.active_count == 0


async def test_capacity_releases_when_task_is_cancelled_before_execution():
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    job_id = f"job_{uuid4()}"
    process_async_job = AsyncMock(return_value=None)

    with patch("agentflow_core.workers.batch_worker.process_async_job", new=process_async_job):
        await worker._process_job(_async_job(job_id))
        task = worker._async_job_tasks[job_id]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)

    process_async_job.assert_not_called()
    assert capacity.active_count == 0


def test_capacity_lease_release_is_idempotent_without_inflating_admission():
    capacity = BatchJobBackgroundCapacity(1)
    first = capacity.try_acquire(tenant="tenant_a", operation="tool_async")
    assert first is not None
    first.release()
    first.release()

    second = capacity.try_acquire(tenant="tenant_b", operation="kb_refresh")
    assert second is not None
    assert capacity.try_acquire(tenant="tenant_c", operation="kb_ingest") is None
    assert capacity.active_count == 1
    second.release()


def test_capacity_emits_process_and_tenant_observability_without_job_tags():
    now = [10.0]
    with (
        patch("agentflow_core.workers.batch_capacity.safe_gauge") as gauge,
        patch("agentflow_core.workers.batch_capacity.safe_histogram") as histogram,
        patch("agentflow_core.workers.batch_capacity.safe_increment") as increment,
    ):
        capacity = BatchJobBackgroundCapacity(1, clock=lambda: now[0])
        lease_a = capacity.try_acquire(tenant="tenant_a", operation="tool_async")
        assert lease_a is not None
        assert capacity.try_acquire(tenant="tenant_b", operation="kb_refresh") is None
        now[0] = 11.5
        lease_a.release()
        lease_b = capacity.try_acquire(tenant="tenant_b", operation="kb_refresh")
        assert lease_b is not None
        lease_b.release()

    metric_calls = [*gauge.call_args_list, *histogram.call_args_list, *increment.call_args_list]
    metric_names = {call.args[0] for call in metric_calls}
    assert {
        "worker.batch.background.capacity",
        "worker.batch.background.active",
        "worker.batch.background.waiting_tenants",
        "worker.batch.background.active_by_tenant",
        "worker.batch.background.deferred",
        "worker.batch.background.admitted",
        "worker.batch.background.wait_ms",
        "worker.batch.background.lease_hold_ms",
    }.issubset(metric_names)
    assert all("job" not in tag for call in metric_calls for tag in (call.kwargs.get("tags") or []))
