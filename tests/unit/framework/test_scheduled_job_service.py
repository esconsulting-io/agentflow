"""Unit coverage for scheduled job catalog drift detection + activate upsert shape."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.database import connection
from framework.services import scheduled_job_service
from framework.workers.scheduled_job_handlers import DEFAULT_SCHEDULED_JOBS

_ACTIVE_JOB = DEFAULT_SCHEDULED_JOBS[0]
_INACTIVE_JOB = DEFAULT_SCHEDULED_JOBS[1]
_MISSING_JOB = DEFAULT_SCHEDULED_JOBS[2]
_EXTENSION_JOB = {
    "job_type": "extension_reaper",
    "schedule": "15 * * * *",
    "timezone": "UTC",
}


class _FakeResult:
    def __init__(self, rows: list[dict]):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows

    def one(self):
        return self._rows[0]


class _FakeSession:
    def __init__(self, rows: list[dict]):
        self._rows = rows
        self.executed: list[tuple[str, dict]] = []
        self.committed = False

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.executed.append((sql, params or {}))
        return _FakeResult(self._rows)

    async def commit(self):
        self.committed = True

    @asynccontextmanager
    async def begin(self):
        yield
        await self.commit()


class _FakeSessionContext:
    def __init__(self, session: _FakeSession):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, exc_type, exc, tb):
        return False


async def test_find_catalog_drift_reports_missing_and_inactive(monkeypatch):
    session = _FakeSession(
        [
            {"job_type": _ACTIVE_JOB["job_type"], "active": True},
            {"job_type": _INACTIVE_JOB["job_type"], "active": False},
        ]
    )
    monkeypatch.setattr(
        scheduled_job_service,
        "get_scheduled_job_specs",
        lambda _tenant=None: DEFAULT_SCHEDULED_JOBS + (_EXTENSION_JOB,),
    )
    _patch_tenant_database(monkeypatch, session)

    drift = await scheduled_job_service.find_catalog_drift("tenant-a")

    reasons = {item["job_type"]: item["reason"] for item in drift}
    assert reasons[_INACTIVE_JOB["job_type"]] == "inactive"
    assert reasons[_MISSING_JOB["job_type"]] == "missing"
    assert reasons[_EXTENSION_JOB["job_type"]] == "missing"
    assert _ACTIVE_JOB["job_type"] not in reasons


async def test_activate_scheduled_job_upserts_catalog_defaults(monkeypatch):
    next_run = datetime(2026, 7, 25, 8, 0, tzinfo=timezone.utc)
    returned = {
        "id": "11111111-1111-1111-1111-111111111111",
        "job_type": _INACTIVE_JOB["job_type"],
        "schedule": _INACTIVE_JOB["schedule"],
        "timezone": _INACTIVE_JOB["timezone"],
        "active": True,
        "next_run_at": next_run,
        "last_run_at": None,
        "last_error": None,
        "last_duration_ms": None,
        "created_at": next_run,
        "updated_at": next_run,
    }
    session = _FakeSession([returned])
    _patch_tenant_database(monkeypatch, session)
    monkeypatch.setattr(connection, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(scheduled_job_service, "calculate_next_run", lambda _schedule, _tz: next_run)

    result = await scheduled_job_service.activate_scheduled_job(_INACTIVE_JOB["job_type"])

    assert result["active"] is True
    assert result["job_type"] == _INACTIVE_JOB["job_type"]
    assert session.committed is True
    sql, params = session.executed[0]
    assert "ON CONFLICT (job_type) DO UPDATE SET" in sql
    assert "active = true" in sql
    assert "tenant_id" not in params
    assert params["job_type"] == _INACTIVE_JOB["job_type"]
    assert params["next_run_at"] == next_run


async def test_activate_scheduled_job_accepts_extension_catalog_job(monkeypatch):
    next_run = datetime(2026, 7, 25, 8, 0, tzinfo=timezone.utc)
    returned = {
        "id": "22222222-2222-2222-2222-222222222222",
        "job_type": _EXTENSION_JOB["job_type"],
        "schedule": _EXTENSION_JOB["schedule"],
        "timezone": _EXTENSION_JOB["timezone"],
        "active": True,
        "next_run_at": next_run,
        "last_run_at": None,
        "last_error": None,
        "last_duration_ms": None,
        "created_at": next_run,
        "updated_at": next_run,
    }
    session = _FakeSession([returned])
    monkeypatch.setattr(
        scheduled_job_service,
        "get_scheduled_job_specs",
        lambda _tenant=None: DEFAULT_SCHEDULED_JOBS + (_EXTENSION_JOB,),
    )
    _patch_tenant_database(monkeypatch, session)
    monkeypatch.setattr(connection, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(scheduled_job_service, "calculate_next_run", lambda _schedule, _tz: next_run)

    result = await scheduled_job_service.activate_scheduled_job(_EXTENSION_JOB["job_type"])

    assert result["job_type"] == _EXTENSION_JOB["job_type"]
    assert session.committed is True


async def test_activate_scheduled_job_rejects_unknown_type(monkeypatch):
    monkeypatch.setattr(connection, "get_current_tenant", lambda: "tenant-a")
    with pytest.raises(scheduled_job_service.UnknownScheduledJobTypeError):
        await scheduled_job_service.activate_scheduled_job("not_a_real_job")


async def test_activate_scheduled_job_rejects_noncanonical_type(monkeypatch):
    monkeypatch.setattr(connection, "get_current_tenant", lambda: "tenant-a")
    with pytest.raises(scheduled_job_service.UnknownScheduledJobTypeError):
        await scheduled_job_service.activate_scheduled_job(" recommendation_generation ")


async def test_poll_tenant_warns_once_on_catalog_drift(monkeypatch):
    import importlib.util
    from pathlib import Path
    import sys

    worker_path = Path(__file__).resolve().parents[3] / "framework" / "workers" / "scheduled_job_worker.py"
    spec = importlib.util.spec_from_file_location("scheduled_job_worker_drift_under_test", worker_path)
    assert spec is not None and spec.loader is not None
    worker = importlib.util.module_from_spec(spec)
    # A dataclass resolves its module through sys.modules while the module executes.
    monkeypatch.setitem(sys.modules, spec.name, worker)
    spec.loader.exec_module(worker)

    warnings: list[dict] = []
    increments: list[tuple] = []

    class _FakeTenantContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _Metrics:
        def increment(self, metric, tags=None):
            increments.append((metric, tags))

        def histogram(self, *_args, **_kwargs):
            return None

    async def _find_catalog_drift(_tenant_id):
        return [{"job_type": "recommendation_generation", "reason": "inactive"}]

    async def _reap(*, lane):
        return 0

    async def _claim(_tenant_id, *, lane):
        return []

    monkeypatch.setattr(worker, "tenant_context", lambda _tenant_id: _FakeTenantContext())
    monkeypatch.setattr(worker, "reap_stale_executions", _reap)
    monkeypatch.setattr(worker, "execution_store", replace(worker.execution_store, claim_due_jobs=_claim))
    monkeypatch.setattr(worker, "metrics_client", _Metrics())
    monkeypatch.setattr(
        worker.logger,
        "warning",
        lambda message, **kwargs: warnings.append({"message": message, **kwargs}),
    )
    monkeypatch.setattr(
        "framework.services.scheduled_job_service.find_catalog_drift",
        _find_catalog_drift,
    )

    await worker.poll_tenant("tenant-a")

    assert len(warnings) == 1
    assert warnings[0]["event"] == "worker.scheduled.catalog_drift"
    assert increments == [("worker.scheduled.catalog_drift", ["tenant:tenant-a"])]


def _patch_tenant_database(monkeypatch, session: _FakeSession) -> None:
    database = SimpleNamespace(async_session_factory=lambda: _FakeSessionContext(session))
    monkeypatch.setattr(connection, "get_database", AsyncMock(return_value=database))
