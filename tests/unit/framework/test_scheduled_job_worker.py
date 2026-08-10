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


def test_scheduled_job_handler_registration_is_idempotent_and_rejects_replacement():
    scheduled_job_worker = _load_scheduled_job_worker()

    async def owner(_tenant_id, _config):
        return None

    async def replacement(_tenant_id, _config):
        return None

    scheduled_job_worker.register_job_handler("customer_refresh", owner)
    scheduled_job_worker.register_job_handler("customer_refresh", owner)

    with pytest.raises(ValueError, match="already registered"):
        scheduled_job_worker.register_job_handler("customer_refresh", replacement)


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


class _FakeRowcountResult:
    def __init__(self, rowcount: int):
        self.rowcount = rowcount


class _FakeSession:
    def __init__(self, due_rows: list[dict], *, advance_rowcount: int = 1):
        self.due_rows = due_rows
        self.advance_rowcount = advance_rowcount
        self.executions: list[dict] = []
        self.statements: list[str] = []
        self.statement_params: list[object] = []
        self.updates: list[dict] = []
        self.committed = False
        self.rolled_back = False

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        self.statement_params.append(params)
        params = params or {}
        if "SELECT id, job_type" in sql:
            return _FakeMappingResult(self.due_rows)
        if "INSERT INTO scheduled_job_executions" in sql:
            self.executions.append(params)
            return _FakeFirstResult((params["id"],))
        if "UPDATE scheduled_jobs SET next_run_at" in sql:
            self.updates.append(params)
            return _FakeRowcountResult(self.advance_rowcount)
        if "UPDATE scheduled_jobs" in sql and "SET next_run_at" in sql:
            self.updates.append(params)
            return _FakeRowcountResult(self.advance_rowcount)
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

    async def _handler(_tenant_id, _config):
        return None

    scheduled_job_worker.register_job_handler("account_summary_refresh", _handler)

    claimed = await scheduled_job_worker._claim_due_jobs("tenant-a")

    assert len(claimed) == 1
    assert claimed[0]["execution_key"] == "job-123:2026-04-25T12:30:00+00:00"
    assert claimed[0]["scheduled_run_at"] == scheduled_run_at
    assert session.executions[0]["execution_key"] == "job-123:2026-04-25T12:30:00+00:00"
    assert session.updates == [
        {
            "id": "job-123",
            "tenant_id": "tenant-a",
            "next_run": next_run,
            "scheduled_run_at": scheduled_run_at,
        }
    ]
    assert any("FOR UPDATE SKIP LOCKED" in statement for statement in session.statements)
    assert "job_type = ANY" in session.statements[0]
    assert session.statement_params[0]["registered_job_types"] == ["account_summary_refresh"]
    assert any("'queued', now()" in statement for statement in session.statements)
    assert session.committed is True
    assert session.rolled_back is False


@pytest.mark.asyncio
async def test_claim_due_jobs_skips_null_scheduled_run_at(monkeypatch):
    scheduled_job_worker = _load_scheduled_job_worker()
    session = _FakeSession(
        [
            {
                "id": "job-null",
                "job_type": "account_summary_refresh",
                "schedule": "*/5 * * * *",
                "timezone": "UTC",
                "config_json": {},
                "scheduled_run_at": None,
            }
        ]
    )

    monkeypatch.setattr(scheduled_job_worker, "get_async_session", lambda: _FakeSessionContext(session))

    async def _handler(_tenant_id, _config):
        return None

    scheduled_job_worker.register_job_handler("account_summary_refresh", _handler)

    claimed = await scheduled_job_worker._claim_due_jobs("tenant-a")

    assert claimed == []
    assert session.executions == []
    assert session.updates == []
    assert session.committed is True
    assert session.rolled_back is False


@pytest.mark.asyncio
async def test_claim_due_jobs_leaves_config_shape_validation_to_poll_tenant(monkeypatch):
    scheduled_job_worker = _load_scheduled_job_worker()
    scheduled_run_at = datetime(2026, 4, 25, 12, 30, tzinfo=timezone.utc)
    next_run = datetime(2026, 4, 25, 12, 35, tzinfo=timezone.utc)
    session = _FakeSession(
        [
            {
                "id": "job-bad-config",
                "job_type": "account_summary_refresh",
                "schedule": "*/5 * * * *",
                "timezone": "UTC",
                "config_json": "",
                "scheduled_run_at": scheduled_run_at,
            }
        ]
    )

    monkeypatch.setattr(scheduled_job_worker, "get_async_session", lambda: _FakeSessionContext(session))
    monkeypatch.setattr(scheduled_job_worker, "_calculate_next_run", lambda _schedule, _tz: next_run)

    async def _handler(_tenant_id, _config):
        return None

    scheduled_job_worker.register_job_handler("account_summary_refresh", _handler)

    claimed = await scheduled_job_worker._claim_due_jobs("tenant-a")

    assert len(claimed) == 1
    assert claimed[0]["config_json"] == ""
    assert session.executions[0]["job_id"] == "job-bad-config"
    assert session.updates == [
        {
            "id": "job-bad-config",
            "tenant_id": "tenant-a",
            "next_run": next_run,
            "scheduled_run_at": scheduled_run_at,
        }
    ]
    assert session.committed is True
    assert session.rolled_back is False


@pytest.mark.asyncio
async def test_claim_due_jobs_rolls_back_when_advance_update_does_not_match(monkeypatch):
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
        ],
        advance_rowcount=0,
    )

    monkeypatch.setattr(scheduled_job_worker, "get_async_session", lambda: _FakeSessionContext(session))
    monkeypatch.setattr(scheduled_job_worker, "_calculate_next_run", lambda _schedule, _tz: next_run)

    async def _handler(_tenant_id, _config):
        return None

    scheduled_job_worker.register_job_handler("account_summary_refresh", _handler)

    with pytest.raises(RuntimeError, match="changed before its due occurrence"):
        await scheduled_job_worker._claim_due_jobs("tenant-a")

    assert session.executions[0]["execution_key"] == "job-123:2026-04-25T12:30:00+00:00"
    assert session.updates == [
        {
            "id": "job-123",
            "tenant_id": "tenant-a",
            "next_run": next_run,
            "scheduled_run_at": scheduled_run_at,
        }
    ]
    assert session.committed is False
    assert session.rolled_back is True


@pytest.mark.asyncio
async def test_claim_due_jobs_without_registered_handlers_performs_no_io(monkeypatch):
    scheduled_job_worker = _load_scheduled_job_worker()

    def fail_session():
        raise AssertionError("stale jobs without code handlers must not reach the database")

    monkeypatch.setattr(scheduled_job_worker, "get_async_session", fail_session)

    assert await scheduled_job_worker._claim_due_jobs("tenant-a") == []


def test_poll_timeout_exceeds_handler_budget_for_all_claims():
    scheduled_job_worker = _load_scheduled_job_worker()

    assert scheduled_job_worker.POLL_TENANT_TIMEOUT_SECONDS > (
        scheduled_job_worker.HANDLER_TIMEOUT_SECONDS * scheduled_job_worker.CLAIM_LIMIT
    )
    assert scheduled_job_worker.STALE_QUEUED_EXECUTION_AFTER_SECONDS > (
        scheduled_job_worker.HANDLER_TIMEOUT_SECONDS * scheduled_job_worker.CLAIM_LIMIT
    )


def test_jsonb_param_serializes_objects_for_sql_cast():
    scheduled_job_worker = _load_scheduled_job_worker()

    assert scheduled_job_worker._jsonb_param({"ok": True, "count": 2}) == '{"ok": true, "count": 2}'


def test_jsonb_param_rejects_non_json_values():
    scheduled_job_worker = _load_scheduled_job_worker()

    with pytest.raises(TypeError):
        scheduled_job_worker._jsonb_param({"when": datetime.now(timezone.utc)})


class _FakeTenantContext:
    async def __aenter__(self):
        return None

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _NoopMetrics:
    def increment(self, *_args, **_kwargs):
        return None

    def histogram(self, *_args, **_kwargs):
        return None


@pytest.mark.asyncio
async def test_poll_tenant_rejects_falsey_non_object_config(monkeypatch):
    scheduled_job_worker = _load_scheduled_job_worker()
    completed: list[tuple[str, str, str | None, object]] = []
    started: list[str] = []

    async def _handler(_tenant_id, _config):
        pytest.fail("handler should not run for malformed config_json")

    async def _complete_execution(exec_id, status, error=None, result_json=None):
        completed.append((exec_id, status, error, result_json))

    async def _mark_execution_started(exec_id):
        started.append(exec_id)
        return True

    async def _reap_stale_executions(_tenant_id):
        return 0

    async def _claim_due_jobs(_tenant_id, *, limit):
        return [
            {
                "id": "job-1",
                "job_type": "demo",
                "config_json": "",
                "execution_id": "exec-1",
                "execution_key": "job-1:2026-06-10T12:00:00+00:00",
            }
        ]

    scheduled_job_worker.register_job_handler("demo", _handler)
    monkeypatch.setattr(scheduled_job_worker, "tenant_context", lambda _tenant_id: _FakeTenantContext())
    monkeypatch.setattr(scheduled_job_worker, "reap_stale_executions", _reap_stale_executions)
    monkeypatch.setattr(scheduled_job_worker, "_claim_due_jobs", _claim_due_jobs)
    monkeypatch.setattr(scheduled_job_worker, "_mark_execution_started", _mark_execution_started)
    monkeypatch.setattr(scheduled_job_worker, "_complete_execution", _complete_execution)
    monkeypatch.setattr(scheduled_job_worker, "_metrics", _NoopMetrics())

    await scheduled_job_worker.poll_tenant("tenant-a")

    assert started == ["exec-1"]
    assert completed == [
        (
            "exec-1",
            "failed",
            "Scheduled job config_json must be an object, got str",
            None,
        )
    ]


@pytest.mark.asyncio
async def test_poll_tenant_fails_non_json_handler_result(monkeypatch):
    scheduled_job_worker = _load_scheduled_job_worker()
    completed: list[tuple[str, str, str | None, object]] = []
    updates: list[tuple[str, str | None]] = []

    async def _handler(_tenant_id, _config):
        return {"when": datetime.now(timezone.utc)}

    async def _complete_execution(exec_id, status, error=None, result_json=None):
        completed.append((exec_id, status, error, result_json))

    async def _update_job_after_run(job_id, _duration_ms, error=None):
        updates.append((job_id, error))

    async def _mark_execution_started(_exec_id):
        return True

    async def _reap_stale_executions(_tenant_id):
        return 0

    async def _claim_due_jobs(_tenant_id, *, limit):
        return [
            {
                "id": "job-1",
                "job_type": "demo",
                "config_json": {},
                "execution_id": "exec-1",
                "execution_key": "job-1:2026-06-10T12:00:00+00:00",
            }
        ]

    scheduled_job_worker.register_job_handler("demo", _handler)
    monkeypatch.setattr(scheduled_job_worker, "tenant_context", lambda _tenant_id: _FakeTenantContext())
    monkeypatch.setattr(scheduled_job_worker, "reap_stale_executions", _reap_stale_executions)
    monkeypatch.setattr(scheduled_job_worker, "_claim_due_jobs", _claim_due_jobs)
    monkeypatch.setattr(scheduled_job_worker, "_mark_execution_started", _mark_execution_started)
    monkeypatch.setattr(scheduled_job_worker, "_complete_execution", _complete_execution)
    monkeypatch.setattr(scheduled_job_worker, "_update_job_after_run", _update_job_after_run)
    monkeypatch.setattr(scheduled_job_worker, "_metrics", _NoopMetrics())

    await scheduled_job_worker.poll_tenant("tenant-a")

    assert len(completed) == 1
    exec_id, status, error, result_json = completed[0]
    assert exec_id == "exec-1"
    assert status == "failed"
    assert "not JSON serializable" in str(error)
    assert result_json is None
    assert updates == [("job-1", error)]


@pytest.mark.asyncio
async def test_poll_tenant_records_typed_timeout_result(monkeypatch):
    scheduled_job_worker = _load_scheduled_job_worker()
    completed: list[tuple[str, str, str | None, object]] = []
    updates: list[tuple[str, str | None]] = []

    async def _handler(_tenant_id, _config):
        await scheduled_job_worker.asyncio.sleep(1)

    async def _complete_execution(exec_id, status, error=None, result_json=None):
        completed.append((exec_id, status, error, result_json))

    async def _update_job_after_run(job_id, _duration_ms, error=None):
        updates.append((job_id, error))

    async def _mark_execution_started(_exec_id):
        return True

    async def _reap_stale_executions(_tenant_id):
        return 0

    async def _claim_due_jobs(_tenant_id, *, limit):
        return [
            {
                "id": "job-1",
                "job_type": "demo",
                "config_json": {},
                "execution_id": "exec-1",
                "execution_key": "job-1:2026-06-10T12:00:00+00:00",
            }
        ]

    scheduled_job_worker.register_job_handler("demo", _handler)
    monkeypatch.setattr(scheduled_job_worker, "HANDLER_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(scheduled_job_worker, "tenant_context", lambda _tenant_id: _FakeTenantContext())
    monkeypatch.setattr(scheduled_job_worker, "reap_stale_executions", _reap_stale_executions)
    monkeypatch.setattr(scheduled_job_worker, "_claim_due_jobs", _claim_due_jobs)
    monkeypatch.setattr(scheduled_job_worker, "_mark_execution_started", _mark_execution_started)
    monkeypatch.setattr(scheduled_job_worker, "_complete_execution", _complete_execution)
    monkeypatch.setattr(scheduled_job_worker, "_update_job_after_run", _update_job_after_run)
    monkeypatch.setattr(scheduled_job_worker, "_metrics", _NoopMetrics())

    await scheduled_job_worker.poll_tenant("tenant-a")

    assert len(completed) == 1
    exec_id, status, error, result_json = completed[0]
    assert exec_id == "exec-1"
    assert status == "failed"
    assert error == "Handler timed out after 0.01s"
    assert result_json == {"failure_type": "handler_timeout", "timeout_seconds": 0.01}
    assert updates == [("job-1", error)]


class _FakeReapSession:
    def __init__(self):
        self.statements: list[str] = []
        self.params: list[dict] = []
        self.committed = False

    async def execute(self, statement, params=None):
        self.statements.append(str(statement))
        self.params.append(params or {})
        return _FakeRowcountResult(3)

    async def commit(self):
        self.committed = True


@pytest.mark.asyncio
async def test_reap_stale_executions_marks_orphaned_running_rows_failed(monkeypatch):
    scheduled_job_worker = _load_scheduled_job_worker()
    session = _FakeReapSession()

    monkeypatch.setattr(scheduled_job_worker, "get_async_session", lambda: _FakeSessionContext(session))

    stale_after_seconds = 60
    stale_queued_after_seconds = 180
    assert stale_after_seconds != scheduled_job_worker.HANDLER_TIMEOUT_SECONDS

    reaped = await scheduled_job_worker.reap_stale_executions(
        "tenant-a",
        stale_after_seconds=stale_after_seconds,
        stale_queued_after_seconds=stale_queued_after_seconds,
    )

    assert reaped == 3
    assert session.committed is True
    assert "UPDATE scheduled_job_executions" in session.statements[0]
    assert "status = 'running'" in session.statements[0]
    assert "status = 'queued'" in session.statements[0]
    assert "started_at < :running_cutoff" in session.statements[0]
    assert "started_at < :queued_cutoff" in session.statements[0]
    assert session.params[0]["tenant_id"] == "tenant-a"
    assert f"running={stale_after_seconds}s" in session.params[0]["error"]
    assert f"queued={stale_queued_after_seconds}s" in session.params[0]["error"]


class _FakeStartSession:
    def __init__(self, rowcount: int = 1):
        self.rowcount = rowcount
        self.statements: list[str] = []
        self.params: list[dict] = []
        self.committed = False

    async def execute(self, statement, params=None):
        self.statements.append(str(statement))
        self.params.append(params or {})
        return _FakeRowcountResult(self.rowcount)

    async def commit(self):
        self.committed = True


@pytest.mark.asyncio
async def test_mark_execution_started_transitions_queued_claim_to_running(monkeypatch):
    scheduled_job_worker = _load_scheduled_job_worker()
    session = _FakeStartSession()

    monkeypatch.setattr(scheduled_job_worker, "get_async_session", lambda: _FakeSessionContext(session))

    started = await scheduled_job_worker._mark_execution_started("exec-1")

    assert started is True
    assert session.committed is True
    assert "SET status = 'running', started_at = now()" in session.statements[0]
    assert "status = 'queued'" in session.statements[0]
    assert session.params[0] == {"id": "exec-1"}


@pytest.mark.asyncio
async def test_poll_tenant_runs_handler_as_tenant_service_principal(monkeypatch):
    """Handlers execute under a tenant-scoped service principal (so warehouse
    GraphQL authenticates), the DB-routing tenant survives for the bookkeeping
    writes, and the tool-context is restored once the job finishes."""
    scheduled_job_worker = _load_scheduled_job_worker()
    from framework.context.tool_context import clear_context, get_auth_principal, get_tenant_id
    from framework.database.connection import get_current_tenant

    clear_context()
    seen: dict = {}

    async def _handler(_tenant_id, _config):
        principal = get_auth_principal()
        seen["tool_tenant"] = get_tenant_id()
        seen["db_tenant"] = get_current_tenant()
        seen["principal_kind"] = principal.principal_kind if principal else None
        seen["token_use"] = principal.token_use if principal else None
        seen["principal_tenant"] = principal.tenant_name if principal else None
        return {"ok": True}

    async def _complete_execution(_exec_id, status, error=None, result_json=None):
        seen["status"] = status
        # Regression guard: the service-principal scope must NOT clear the DB-routing
        # tenant that get_async_session relies on for the bookkeeping writes.
        seen["db_tenant_at_complete"] = get_current_tenant()

    async def _mark_execution_started(_exec_id):
        return True

    async def _reap_stale_executions(_tenant_id):
        return 0

    async def _claim_due_jobs(_tenant_id, *, limit):
        return [
            {
                "id": "job-1",
                "job_type": "demo-svc",
                "config_json": {},
                "execution_id": "exec-1",
                "execution_key": "job-1:2026-06-10T12:00:00+00:00",
            }
        ]

    async def _update_job_after_run(*_args, **_kwargs):
        return None

    scheduled_job_worker.register_job_handler("demo-svc", _handler)
    # Use the REAL connection.tenant_context (it only sets a contextvar, no DB) so the
    # DB-routing tenant is actually established — otherwise this can't catch a scope
    # that wrongly drops it.
    monkeypatch.setattr(scheduled_job_worker, "reap_stale_executions", _reap_stale_executions)
    monkeypatch.setattr(scheduled_job_worker, "_claim_due_jobs", _claim_due_jobs)
    monkeypatch.setattr(scheduled_job_worker, "_mark_execution_started", _mark_execution_started)
    monkeypatch.setattr(scheduled_job_worker, "_complete_execution", _complete_execution)
    monkeypatch.setattr(scheduled_job_worker, "_update_job_after_run", _update_job_after_run)
    monkeypatch.setattr(scheduled_job_worker, "_metrics", _NoopMetrics())

    await scheduled_job_worker.poll_tenant("tenant-a")

    assert seen["status"] == "completed"
    # During the handler: service principal, with both the tool-context and DB-routing
    # tenants pointing at the job's tenant.
    assert seen["tool_tenant"] == "tenant-a"
    assert seen["db_tenant"] == "tenant-a"
    assert seen["principal_tenant"] == "tenant-a"
    assert seen["principal_kind"] == "service"
    assert seen["token_use"] == "internal_proxy"
    # The DB-routing tenant survives the service-principal scope for the bookkeeping writes.
    assert seen["db_tenant_at_complete"] == "tenant-a"
    # Tool-context is restored (not leaked) once poll_tenant returns.
    assert get_auth_principal() is None
    assert get_tenant_id() is None
    clear_context()
