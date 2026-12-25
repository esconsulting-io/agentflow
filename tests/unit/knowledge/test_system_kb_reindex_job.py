from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.batch import system_kb_reindex_job as reindex_job
from agentflow_core.knowledge.system_kbs import SystemKBCatalogBusy
from agentflow_core.workers.batch_worker import BatchJobWorker

TENANT_ID = "tenant-system-kb"


class _Session:
    def __init__(self) -> None:
        self.execute = AsyncMock()
        self.commit = AsyncMock()
        self.rollback = AsyncMock()

    @asynccontextmanager
    async def begin(self):  # noqa: ANN201
        try:
            yield
        except BaseException:
            await self.rollback()
            raise
        await self.commit()

    async def __aenter__(self):  # noqa: ANN204
        return self

    async def __aexit__(self, *_args):  # noqa: ANN204
        return None


class _Database:
    def __init__(self, session: _Session) -> None:
        self._session = session

    def async_session_factory(self) -> _Session:
        return self._session


def _install_reindex(monkeypatch: pytest.MonkeyPatch, reindex_sources) -> None:  # noqa: ANN001
    """Fake the reindex's collaborators: the tenant database, its system KB specs and the source reindex."""
    monkeypatch.setattr(reindex_job, "get_database", AsyncMock(return_value=_Database(_Session())))
    monkeypatch.setattr(reindex_job, "load_tenant_system_kb_specs", AsyncMock(return_value=[]))
    monkeypatch.setattr(reindex_job, "reindex_system_kb_sources", reindex_sources)


def _no_active_job(session: _Session) -> None:
    session.execute.return_value = SimpleNamespace(first=lambda: None)


async def test_enqueue_system_kb_reindex_creates_one_durable_batch_job(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _Session()
    create_job = AsyncMock(return_value=None)
    _no_active_job(session)
    monkeypatch.setattr(reindex_job, "get_database", AsyncMock(return_value=_Database(session)))
    monkeypatch.setattr(reindex_job, "create_job_in_session", create_job)

    submission = await reindex_job.enqueue_system_kb_reindex(tenant_id=TENANT_ID, force_rebuild=True)

    assert submission.status == "queued"
    assert submission.deduplicated is False
    assert submission.job_id.startswith("system_kb_reindex_")
    _, kwargs = create_job.call_args
    assert kwargs["job_id"] == submission.job_id
    assert kwargs["user_id"] is None
    assert kwargs["items"] == [{"force_rebuild": True}]
    assert kwargs["metadata"].operation == reindex_job.SYSTEM_KB_REINDEX_OPERATION
    assert "tenant_id" not in kwargs["metadata"].to_json()
    assert kwargs["metadata"].config == {
        "force_rebuild": True,
        "stale_recovery_policy": reindex_job.FAIL_ON_STALE_RECOVERY_POLICY,
    }
    session.commit.assert_awaited_once()


async def test_enqueue_system_kb_reindex_deduplicates_an_active_job(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _Session()
    create_job = AsyncMock()
    session.execute.return_value = SimpleNamespace(
        first=lambda: SimpleNamespace(id="system_kb_reindex_active", status="processing")
    )
    monkeypatch.setattr(reindex_job, "get_database", AsyncMock(return_value=_Database(session)))
    monkeypatch.setattr(reindex_job, "create_job_in_session", create_job)

    submission = await reindex_job.enqueue_system_kb_reindex(tenant_id=TENANT_ID)

    assert submission == reindex_job.SystemKBReindexSubmission(
        job_id="system_kb_reindex_active",
        status="processing",
        deduplicated=True,
    )
    create_job.assert_not_awaited()
    session.commit.assert_awaited_once()


async def test_process_system_kb_reindex_records_result_and_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    ownership = object()
    stats = {
        "source_kbs_total": 2,
        "source_kbs_indexed": 1,
        "source_kbs_skipped": 1,
        "source_kbs_missing": 0,
        "source_kbs_failed": 0,
    }

    async def run_with_lease(awaitable, claimed_ownership):  # noqa: ANN001, ANN202
        assert claimed_ownership is ownership
        return await awaitable

    monkeypatch.setattr(reindex_job, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(reindex_job, "run_with_processing_lease", run_with_lease)
    _install_reindex(monkeypatch, AsyncMock(return_value=stats))
    save_results = AsyncMock()
    mark_completed = AsyncMock()
    mark_failed = AsyncMock()
    monkeypatch.setattr(reindex_job, "save_results", save_results)
    monkeypatch.setattr(reindex_job, "mark_completed", mark_completed)
    monkeypatch.setattr(reindex_job, "mark_failed", mark_failed)

    await reindex_job.process_system_kb_reindex_job(
        job_id="system_kb_reindex_123",
        request_payload={"force_rebuild": True},
        tenant_id=TENANT_ID,
    )

    save_results.assert_awaited_once_with(
        ownership,
        [{"index": 0, "success": True, "result": stats, "error": None}],
    )
    mark_completed.assert_awaited_once_with(ownership)
    mark_failed.assert_not_awaited()


async def test_process_system_kb_reindex_marks_source_failure_durably(monkeypatch: pytest.MonkeyPatch) -> None:
    ownership = object()

    async def run_with_lease(awaitable, _ownership):  # noqa: ANN001, ANN202
        return await awaitable

    monkeypatch.setattr(reindex_job, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(reindex_job, "run_with_processing_lease", run_with_lease)
    _install_reindex(monkeypatch, AsyncMock(side_effect=RuntimeError("provider failed")))
    mark_failed = AsyncMock()
    monkeypatch.setattr(reindex_job, "mark_failed", mark_failed)

    with pytest.raises(RuntimeError, match="provider failed"):
        await reindex_job.process_system_kb_reindex_job(
            job_id="system_kb_reindex_123",
            request_payload={},
            tenant_id=TENANT_ID,
        )

    mark_failed.assert_awaited_once_with(ownership, "provider failed")


@pytest.mark.parametrize("deferred", [True, False])
async def test_process_system_kb_reindex_defers_catalog_lock_contention_without_failure_budget(
    monkeypatch: pytest.MonkeyPatch,
    deferred: bool,
) -> None:
    ownership = SimpleNamespace(generation=1)

    async def run_with_lease(awaitable, _ownership):  # noqa: ANN001, ANN202
        return await awaitable

    monkeypatch.setattr(reindex_job, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(reindex_job, "run_with_processing_lease", run_with_lease)
    _install_reindex(monkeypatch, AsyncMock(side_effect=SystemKBCatalogBusy("catalog convergence is active")))
    defer = AsyncMock(return_value=deferred)
    mark_failed = AsyncMock()
    monkeypatch.setattr(reindex_job, "defer_processing_job", defer)
    monkeypatch.setattr(reindex_job, "mark_failed", mark_failed)

    await reindex_job.process_system_kb_reindex_job(
        job_id="system_kb_reindex_123",
        request_payload={},
        tenant_id=TENANT_ID,
    )

    defer.assert_awaited_once_with(
        ownership,
        "catalog convergence is active",
        delay_seconds=reindex_job.SYSTEM_KB_REINDEX_LOCK_RETRY_BACKOFF_SECONDS,
    )
    mark_failed.assert_not_awaited()


async def test_process_system_kb_reindex_fails_after_catalog_lock_deferral_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ownership = SimpleNamespace(generation=reindex_job.SYSTEM_KB_REINDEX_LOCK_MAX_DEFERRALS)

    async def run_with_lease(awaitable, _ownership):  # noqa: ANN001, ANN202
        return await awaitable

    monkeypatch.setattr(reindex_job, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(reindex_job, "run_with_processing_lease", run_with_lease)
    _install_reindex(monkeypatch, AsyncMock(side_effect=SystemKBCatalogBusy("catalog convergence is active")))
    defer = AsyncMock()
    mark_failed = AsyncMock()
    monkeypatch.setattr(reindex_job, "defer_processing_job", defer)
    monkeypatch.setattr(reindex_job, "mark_failed", mark_failed)

    await reindex_job.process_system_kb_reindex_job(
        job_id="system_kb_reindex_123",
        request_payload={"force_rebuild": False},
        tenant_id=TENANT_ID,
    )

    mark_failed.assert_awaited_once_with(ownership, "catalog convergence is active")
    defer.assert_not_awaited()


async def test_process_system_kb_reindex_terminalizes_malformed_persisted_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ownership = object()
    monkeypatch.setattr(reindex_job, "mark_processing", AsyncMock(return_value=ownership))
    mark_failed = AsyncMock()
    monkeypatch.setattr(reindex_job, "mark_failed", mark_failed)

    with pytest.raises(ValueError, match="force_rebuild must be a boolean"):
        await reindex_job.process_system_kb_reindex_job(
            job_id="system_kb_reindex_123",
            request_payload={"force_rebuild": "true"},
            tenant_id=TENANT_ID,
        )

    mark_failed.assert_awaited_once_with(ownership, "force_rebuild must be a boolean, got 'true'")


async def test_process_system_kb_reindex_marks_timeout_durably(monkeypatch: pytest.MonkeyPatch) -> None:
    ownership = object()

    async def block_reindex(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        await asyncio.Event().wait()

    async def time_out(awaitable, *, timeout):  # noqa: ANN001, ANN202
        assert timeout == reindex_job.SYSTEM_KB_REINDEX_TIMEOUT_SECONDS
        task = asyncio.create_task(awaitable)
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise TimeoutError

    monkeypatch.setattr(reindex_job, "mark_processing", AsyncMock(return_value=ownership))
    _install_reindex(monkeypatch, block_reindex)
    monkeypatch.setattr(reindex_job.asyncio, "wait_for", time_out)
    mark_failed = AsyncMock()
    monkeypatch.setattr(reindex_job, "mark_failed", mark_failed)

    await reindex_job.process_system_kb_reindex_job(
        job_id="system_kb_reindex_123",
        request_payload={},
        tenant_id=TENANT_ID,
    )

    mark_failed.assert_awaited_once_with(
        ownership,
        f"System KB reindex timed out after {reindex_job.SYSTEM_KB_REINDEX_TIMEOUT_SECONDS}s",
    )


async def test_complete_system_kb_reindex_rejects_lost_completion_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    ownership = SimpleNamespace(job_id="system_kb_reindex_123")
    monkeypatch.setattr(reindex_job, "save_results", AsyncMock())
    monkeypatch.setattr(reindex_job, "mark_completed", AsyncMock(return_value=False))
    monkeypatch.setattr(reindex_job, "get_status", AsyncMock(return_value={"status": "processing"}))

    with pytest.raises(RuntimeError, match="could not be marked completed"):
        await reindex_job._complete_reindex_job(ownership, {})  # noqa: SLF001


async def test_complete_system_kb_reindex_accepts_already_completed_state(monkeypatch: pytest.MonkeyPatch) -> None:
    ownership = SimpleNamespace(job_id="system_kb_reindex_123")
    monkeypatch.setattr(reindex_job, "save_results", AsyncMock())
    monkeypatch.setattr(reindex_job, "mark_completed", AsyncMock(return_value=False))
    monkeypatch.setattr(reindex_job, "get_status", AsyncMock(return_value={"status": "completed"}))

    await reindex_job._complete_reindex_job(ownership, {})  # noqa: SLF001


async def test_process_system_kb_reindex_serializes_cross_tenant_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    active = 0
    peak = 0
    both_started = asyncio.Event()

    async def mark_processing(job_id: str):  # noqa: ANN202
        return SimpleNamespace(job_id=job_id)

    async def run_with_lease(awaitable, _ownership):  # noqa: ANN001, ANN202
        return await awaitable

    async def run_reindex(_db, *, specs, tenant: str, force_rebuild: bool):  # noqa: ANN001, ANN202
        nonlocal active, peak
        assert force_rebuild is False
        active += 1
        peak = max(peak, active)
        if tenant == "tenant-a":
            both_started.set()
            await asyncio.sleep(0.01)
        active -= 1
        return {
            "source_kbs_total": 0,
            "source_kbs_indexed": 0,
            "source_kbs_skipped": 0,
            "source_kbs_missing": 0,
            "source_kbs_failed": 0,
        }

    monkeypatch.setattr(reindex_job, "mark_processing", mark_processing)
    monkeypatch.setattr(reindex_job, "run_with_processing_lease", run_with_lease)
    _install_reindex(monkeypatch, run_reindex)
    monkeypatch.setattr(reindex_job, "save_results", AsyncMock())
    monkeypatch.setattr(reindex_job, "mark_completed", AsyncMock())

    first = asyncio.create_task(
        reindex_job.process_system_kb_reindex_job(job_id="job-a", request_payload={}, tenant_id="tenant-a")
    )
    await both_started.wait()
    second = asyncio.create_task(
        reindex_job.process_system_kb_reindex_job(job_id="job-b", request_payload={}, tenant_id="tenant-b")
    )
    await asyncio.gather(first, second)

    assert peak == 1


async def test_batch_worker_dispatches_system_kb_reindex_as_background_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process_job = AsyncMock()
    monkeypatch.setattr(reindex_job, "process_system_kb_reindex_job", process_job)
    worker = BatchJobWorker(tenant=TENANT_ID)

    await worker._process_job(  # noqa: SLF001 - verifies the durable worker dispatch boundary.
        {
            "id": "system_kb_reindex_123",
            "claim_generation": 0,
            "created_by_user_id": None,
            "metadata": {
                "operation": reindex_job.SYSTEM_KB_REINDEX_OPERATION,
                "tenant_id": TENANT_ID,
                "config": {"force_rebuild": True},
            },
        }
    )
    await worker._async_job_tasks["system_kb_reindex_123"]  # noqa: SLF001

    process_job.assert_awaited_once_with(
        job_id="system_kb_reindex_123",
        request_payload={"force_rebuild": True},
        tenant_id=TENANT_ID,
    )


async def test_batch_worker_terminalizes_malformed_system_kb_reindex_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ownership = object()
    monkeypatch.setattr(reindex_job, "mark_processing", AsyncMock(return_value=ownership))
    mark_failed = AsyncMock()
    monkeypatch.setattr(reindex_job, "mark_failed", mark_failed)
    fail_queued_job = AsyncMock(return_value=False)
    monkeypatch.setattr(
        "agentflow_core.workers.batch_worker.fail_queued_job_if_generation",
        fail_queued_job,
    )
    worker = BatchJobWorker(tenant=TENANT_ID)

    await worker._process_job(  # noqa: SLF001 - verifies malformed durable worker dispatch.
        {
            "id": "system_kb_reindex_invalid",
            "created_by_user_id": None,
            "claim_generation": 3,
            "metadata": {
                "operation": reindex_job.SYSTEM_KB_REINDEX_OPERATION,
                "tenant_id": TENANT_ID,
                "config": {"force_rebuild": "true"},
            },
        }
    )
    await worker._async_job_tasks["system_kb_reindex_invalid"]  # noqa: SLF001

    fail_queued_job.assert_awaited_once_with(
        job_id="system_kb_reindex_invalid",
        claim_generation=3,
        error="force_rebuild must be a boolean, got 'true'",
    )
    mark_failed.assert_awaited_once_with(ownership, "force_rebuild must be a boolean, got 'true'")


async def test_system_kb_reindex_rejects_string_booleans() -> None:
    with pytest.raises(ValueError, match="force_rebuild must be a boolean"):
        await reindex_job.enqueue_system_kb_reindex(tenant_id=TENANT_ID, force_rebuild="true")  # type: ignore[arg-type]
