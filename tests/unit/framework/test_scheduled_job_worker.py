from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_REPO_ROOT = Path(__file__).resolve().parents[3]
_WORKER_PATH = _REPO_ROOT / "framework" / "workers" / "scheduled_job_worker.py"


def _load_scheduled_job_worker():
    spec = importlib.util.spec_from_file_location("scheduled_job_worker_under_test", _WORKER_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_scheduled_job_worker_imports_without_missing_session_helper():
    _load_scheduled_job_worker()


def test_execution_key_uses_scheduled_occurrence_not_processing_minute():
    scheduled_job_worker = _load_scheduled_job_worker()
    scheduled_run_at = datetime(2026, 4, 25, 12, 34, 56, 789000, tzinfo=timezone.utc)

    key = scheduled_job_worker._build_execution_key("job-123", scheduled_run_at)

    assert key == "job-123:2026-04-25T12:34:56+00:00"


def test_execution_key_normalizes_timezone_to_utc():
    scheduled_job_worker = _load_scheduled_job_worker()
    eastern = timezone(timedelta(hours=-4))
    scheduled_run_at = datetime(2026, 4, 25, 8, 34, 56, tzinfo=eastern)

    key = scheduled_job_worker._build_execution_key("job-123", scheduled_run_at)

    assert key == "job-123:2026-04-25T12:34:56+00:00"


class _FakeMappingResult:
    def __init__(self, rows: list[dict]):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows


class _FakeFirstResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeSession:
    def __init__(self, due_rows: list[dict]):
        self.due_rows = due_rows
        self.executions: list[dict] = []
        self.statements: list[str] = []
        self.updates: list[dict] = []
        self.committed = False
        self.rolled_back = False

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        params = params or {}
        if "SELECT id, job_type" in sql:
            return _FakeMappingResult(self.due_rows)
        if "INSERT INTO scheduled_job_executions" in sql:
            self.executions.append(params)
            return _FakeFirstResult((params["id"],))
        if "UPDATE scheduled_jobs SET next_run_at" in sql:
            self.updates.append(params)
            return _FakeFirstResult(None)
        raise AssertionError(f"Unexpected SQL: {sql}")

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.rolled_back = True


class _FakeSessionContext:
    def __init__(self, session: _FakeSession):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.mark.asyncio
async def test_claim_due_jobs_locks_and_keys_execution_by_scheduled_occurrence(monkeypatch):
    scheduled_job_worker = _load_scheduled_job_worker()
    scheduled_run_at = datetime(2026, 4, 25, 12, 30, tzinfo=timezone.utc)
    next_run = datetime(2026, 4, 25, 12, 35, tzinfo=timezone.utc)
    session = _FakeSession(
        [
            {
                "id": "job-123",
                "job_type": "account_summary_refresh",
                "schedule": "*/5 * * * *",
                "timezone": "UTC",
                "config_json": {"batch_size": 10},
                "scheduled_run_at": scheduled_run_at,
            }
        ]
    )

    monkeypatch.setattr(scheduled_job_worker, "get_async_session", lambda: _FakeSessionContext(session))
    monkeypatch.setattr(scheduled_job_worker, "_calculate_next_run", lambda _schedule, _tz: next_run)

    claimed = await scheduled_job_worker._claim_due_jobs("tenant-a")

    assert len(claimed) == 1
    assert claimed[0]["execution_key"] == "job-123:2026-04-25T12:30:00+00:00"
    assert claimed[0]["scheduled_run_at"] == scheduled_run_at
    assert session.executions[0]["execution_key"] == "job-123:2026-04-25T12:30:00+00:00"
    assert session.updates == [{"id": "job-123", "next_run": next_run}]
    assert any("FOR UPDATE SKIP LOCKED" in statement for statement in session.statements)
    assert session.committed is True
    assert session.rolled_back is False
