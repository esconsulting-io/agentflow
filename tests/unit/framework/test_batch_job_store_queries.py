from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.batch import job_store

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _EmptyResult:
    def fetchall(self) -> list[Any]:
        return []


class _MappingResult:
    def __init__(self, row: dict[str, Any]) -> None:
        self._row = row

    def mappings(self) -> _MappingResult:
        return self

    def one(self) -> dict[str, Any]:
        return self._row


class _RowsResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def fetchall(self) -> list[Any]:
        return self._rows


class _RowcountResult:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _FakeSession:
    def __init__(self, results: list[Any] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.results = results or []
        self.committed = False

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self, stmt: Any, params: dict[str, Any]) -> _EmptyResult:
        self.calls.append({"stmt": stmt, "params": params})
        if self.results:
            return self.results.pop(0)
        return _EmptyResult()

    async def commit(self) -> None:
        self.committed = True


class _FakeDatabase:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def async_session_factory(self) -> _FakeSession:
        return self._session


@pytest.mark.asyncio
async def test_get_pending_jobs_omits_tenant_predicate_when_unscoped(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))

    jobs = await job_store.get_pending_jobs(limit=25)

    assert jobs == []
    assert len(session.calls) == 1
    sql = str(session.calls[0]["stmt"])
    assert "WHERE status = 'queued'" in sql
    assert "run_after IS NULL OR run_after <= :now" in sql
    assert "metadata->>'tenant_id'" not in sql
    assert ":tenant_id IS NULL" not in sql
    assert session.calls[0]["params"]["limit"] == 25
    assert session.calls[0]["params"]["now"].tzinfo is timezone.utc


@pytest.mark.asyncio
async def test_get_pending_jobs_uses_typed_tenant_predicate_when_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))

    jobs = await job_store.get_pending_jobs(tenant_id="tenant-a", limit=10)

    assert jobs == []
    assert len(session.calls) == 1
    sql = str(session.calls[0]["stmt"])
    assert "metadata->>'tenant_id' = CAST(:tenant_id AS text)" in sql
    assert ":tenant_id IS NULL" not in sql
    assert session.calls[0]["params"]["tenant_id"] == "tenant-a"
    assert session.calls[0]["params"]["limit"] == 10
    assert session.calls[0]["params"]["now"].tzinfo is timezone.utc


@pytest.mark.asyncio
async def test_retry_processing_job_defers_retries_with_linear_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(results=[_RowcountResult(1)])
    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))

    requeued = await job_store.retry_processing_job(
        "job-1",
        "conversation busy",
        max_attempts=3,
        retry_backoff_seconds=30,
    )

    assert requeued is True
    sql = str(session.calls[0]["stmt"])
    assert "run_after = CASE" in sql
    assert "COALESCE((metadata->>'failed_attempts')::int, 0) + 1" in sql
    assert "INTERVAL '1 second'" in sql
    assert session.calls[0]["params"]["retry_backoff_seconds"] == 30
    assert session.calls[0]["params"]["retry_at"].tzinfo is timezone.utc


@pytest.mark.asyncio
async def test_create_job_rejects_unsupported_creation_status(monkeypatch: pytest.MonkeyPatch) -> None:
    get_database = AsyncMock()
    monkeypatch.setattr(job_store, "get_database", get_database)

    with pytest.raises(ValueError, match="Unsupported batch job creation status"):
        await job_store.create_job(
            "job-1",
            "auth0|user",
            [{"content": "hello"}],
            job_store.JobMetadata(operation="conversation_compression", tenant_id="tenant-a"),
            status_at_creation="completed",
        )

    get_database.assert_not_awaited()


@pytest.mark.asyncio
async def test_recover_stale_batch_jobs_fails_self_managed_jobs_before_requeue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(results=[_MappingResult({"failed_count": 2, "failed_item_count": 4}), _RowcountResult(3)])
    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))

    recovered = await job_store.recover_stale_batch_jobs(tenant_id="tenant-a", stale_after_seconds=10)

    assert recovered == 5
    assert session.committed is True
    assert len(session.calls) == 2
    managed_sql = str(session.calls[0]["stmt"])
    requeue_sql = str(session.calls[1]["stmt"])
    assert "metadata->'config'->>'managed_by' = :managed_by" in managed_sql
    assert "COALESCE(metadata->'config'->>'managed_by', '') <> :managed_by" in requeue_sql
    for operation in job_store.ASYNC_JOB_OPERATIONS:
        assert operation in requeue_sql
    assert session.calls[0]["params"]["managed_by"] == job_store.SELF_MANAGED_JOB_MARKER
    assert session.calls[1]["params"]["managed_by"] == job_store.SELF_MANAGED_JOB_MARKER
    assert session.calls[0]["params"]["tenant_id"] == "tenant-a"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("job_id", "operation"),
    [
        ("goal_progress_job", "goal_progress_follow_up"),
        ("goal_start_job", "goal_start_follow_up"),
    ],
)
async def test_recover_stale_async_jobs_requeues_itemless_goal_jobs(
    monkeypatch: pytest.MonkeyPatch,
    job_id: str,
    operation: str,
) -> None:
    started_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    stale_job = type(
        "Row",
        (),
        {
            "id": job_id,
            "total_items": 0,
            "metadata": {
                "operation": operation,
                "tenant_id": "tenant-a",
                "config": {"conversation_id": "conv_1"},
            },
            "started_at": started_at,
        },
    )()
    session = _FakeSession(
        results=[
            _RowsResult([stale_job]),
            _EmptyResult(),
            _RowsResult([type("Row", (), {"id": job_id})()]),
            _RowcountResult(0),
        ]
    )
    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))

    recovered = await job_store.recover_stale_async_jobs(tenant_id="tenant-a", stale_after_seconds=10)

    assert recovered == 1
    assert session.committed is True
    select_sql = str(session.calls[0]["stmt"])
    item_sql = str(session.calls[1]["stmt"])
    reset_sql = str(session.calls[2]["stmt"])
    assert "metadata->>'operation' IN" in select_sql
    assert operation in select_sql
    assert "LIMIT :limit" in select_sql
    assert session.calls[0]["params"]["limit"] == job_store.STALE_ASYNC_RECOVERY_BATCH_SIZE
    assert "job_id = ANY(CAST(:job_ids AS VARCHAR(255)[]))" in item_sql
    assert session.calls[1]["params"]["job_ids"] == [job_id]
    assert "SET status = 'queued'" in reset_sql
    assert "FROM unnest(" in reset_sql
    assert session.calls[2]["params"]["job_ids"] == [job_id]


@pytest.mark.asyncio
async def test_recover_stale_async_jobs_batches_item_reads_and_resets(monkeypatch: pytest.MonkeyPatch) -> None:
    started_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    stale_jobs = [
        SimpleNamespace(
            id=f"goal_job_{index}",
            total_items=1,
            metadata={
                "operation": "goal_checkpoint_after_run",
                "tenant_id": "tenant-a",
                "config": {"conversation_id": f"conv_{index}"},
            },
            started_at=started_at,
        )
        for index in range(2)
    ]
    item_rows = [SimpleNamespace(job_id=job.id, status="processing", result=None, error=None) for job in stale_jobs]
    session = _FakeSession(
        results=[
            _RowsResult(stale_jobs),
            _RowsResult(item_rows),
            _RowsResult([SimpleNamespace(id=job.id) for job in stale_jobs]),
            _RowcountResult(2),
        ]
    )
    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))

    recovered = await job_store.recover_stale_async_jobs(tenant_id="tenant-a", stale_after_seconds=10, limit=2)

    assert recovered == 2
    assert session.committed is True
    assert len(session.calls) == 4
    assert session.calls[0]["params"]["limit"] == 2
    expected_job_ids = [job.id for job in stale_jobs]
    assert session.calls[1]["params"]["job_ids"] == expected_job_ids
    assert session.calls[2]["params"]["job_ids"] == expected_job_ids
    assert session.calls[3]["params"]["job_ids"] == expected_job_ids
    assert "WHERE job_id = ANY" in str(session.calls[1]["stmt"])
    assert "WHERE job_id = ANY" in str(session.calls[3]["stmt"])
