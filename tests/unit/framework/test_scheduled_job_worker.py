from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys
from unittest.mock import AsyncMock

import pytest

from agentflow_core.workers import scheduled_job_registry

_REPO_ROOT = Path(__file__).resolve().parents[3]
_WORKER_PATH = _REPO_ROOT / "agentflow_core" / "workers" / "scheduled_job_worker.py"


def _load_scheduled_job_worker():
    spec = importlib.util.spec_from_file_location("scheduled_job_worker_under_test", _WORKER_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # A dataclass resolves its module through sys.modules while the module executes.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _isolate_scheduled_handlers(monkeypatch):
    # The freshly loaded worker and its registration module must share the test's registry.
    monkeypatch.setattr(scheduled_job_registry, "job_handlers", {})


def test_scheduled_job_handler_registration_is_idempotent_and_rejects_replacement():
    scheduled_job_worker = _load_scheduled_job_worker()
    assert scheduled_job_worker.job_handlers is scheduled_job_registry.job_handlers

    async def owner(_tenant_id, _config):
        return None

    async def replacement(_tenant_id, _config):
        return None

    scheduled_job_registry.register_job_handler("customer_refresh", owner)
    scheduled_job_registry.register_job_handler("customer_refresh", owner)

    with pytest.raises(ValueError, match="already registered"):
        scheduled_job_registry.register_job_handler("customer_refresh", replacement)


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


async def test_claim_due_jobs_without_registered_handlers_performs_no_io(monkeypatch):
    from agentflow_core.workers import scheduled_job_worker

    saved_handlers = dict(scheduled_job_worker.job_handlers)
    scheduled_job_worker.job_handlers.clear()

    def fail_session():
        raise AssertionError("stale jobs without code handlers must not reach the database")

    try:
        monkeypatch.setattr(scheduled_job_worker, "tenant_write_scope", _owned_scope(fail_session))
        assert await scheduled_job_worker._claim_due_jobs("tenant-a") == []
    finally:
        scheduled_job_worker.job_handlers.clear()
        scheduled_job_worker.job_handlers.update(saved_handlers)


@pytest.mark.parametrize("lane", ["general", "funder_recovery", "reporting"])
async def test_worker_lanes_claim_only_their_allowed_jobs(monkeypatch, lane):
    from unittest.mock import AsyncMock, MagicMock

    from agentflow_core.workers import scheduled_job_worker as worker

    # Keep expected ownership independent of the production partition: widening
    # that partition must not silently move reporting or provider work to recovery.
    recovery_jobs = {"funder_reservation_recovery", "funder_hourly_reconciliation"}
    general_jobs = {"usage_summary_daily", "account_summary_refresh"}
    names = general_jobs | recovery_jobs
    monkeypatch.setattr(worker, "job_handlers", {name: AsyncMock() for name in names})
    result = MagicMock()
    result.mappings.return_value.all.return_value = []
    session = MagicMock(execute=AsyncMock(return_value=result), commit=AsyncMock(), rollback=AsyncMock())
    monkeypatch.setattr(worker, "tenant_write_scope", _owned_scope(lambda: _FakeSessionContext(session)))
    assert await worker._claim_due_jobs("tenant", lane=worker.ScheduledJobLane(lane)) == []
    selected = set(session.execute.call_args.args[1]["registered_job_types"])
    assert (
        selected
        == {"general": general_jobs, "funder_recovery": recovery_jobs, "reporting": {"usage_summary_daily"}}[lane]
    )


class _FakeRowcountResult:
    def __init__(self, rowcount: int):
        self.rowcount = rowcount


class _FakeSessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _owned_scope(open_session):
    """``tenant_write_scope`` with no caller session: open one from ``open_session`` and own its transaction."""

    @asynccontextmanager
    async def _tenant_write_scope(caller_session):
        assert caller_session is None
        async with open_session() as session, session.begin():
            yield session

    return _tenant_write_scope


class _FakeTransaction:
    """``AsyncSession.begin()``: commits when the block exits cleanly, rolls back when it raises."""

    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return None

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is None:
            await self.session.commit()
        return False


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

    async def _reap_stale_executions(*, lane):
        return 0

    async def _claim_due_jobs(_tenant_id, *, lane):
        return [
            {
                "id": "job-1",
                "job_type": "demo",
                "config_json": "",
                "execution_id": "exec-1",
                "execution_key": "job-1:2026-06-10T12:00:00+00:00",
            }
        ]

    scheduled_job_registry.register_job_handler("demo", _handler)
    monkeypatch.setattr(scheduled_job_worker, "tenant_context", lambda _tenant_id: _FakeTenantContext())
    monkeypatch.setattr(scheduled_job_worker, "reap_stale_executions", _reap_stale_executions)
    monkeypatch.setattr(
        scheduled_job_worker,
        "execution_store",
        replace(
            scheduled_job_worker.execution_store,
            claim_due_jobs=_claim_due_jobs,
            mark_execution_started=_mark_execution_started,
            complete_execution=_complete_execution,
        ),
    )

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

    async def _reap_stale_executions(*, lane):
        return 0

    async def _claim_due_jobs(_tenant_id, *, lane):
        return [
            {
                "id": "job-1",
                "job_type": "demo",
                "config_json": {},
                "execution_id": "exec-1",
                "execution_key": "job-1:2026-06-10T12:00:00+00:00",
            }
        ]

    scheduled_job_registry.register_job_handler("demo", _handler)
    monkeypatch.setattr(scheduled_job_worker, "tenant_context", lambda _tenant_id: _FakeTenantContext())
    monkeypatch.setattr(scheduled_job_worker, "reap_stale_executions", _reap_stale_executions)
    monkeypatch.setattr(
        scheduled_job_worker,
        "execution_store",
        replace(
            scheduled_job_worker.execution_store,
            claim_due_jobs=_claim_due_jobs,
            mark_execution_started=_mark_execution_started,
            complete_execution=_complete_execution,
            update_job_after_run=_update_job_after_run,
        ),
    )

    await scheduled_job_worker.poll_tenant("tenant-a")

    assert len(completed) == 1
    exec_id, status, error, result_json = completed[0]
    assert exec_id == "exec-1"
    assert status == "failed"
    assert "not JSON serializable" in str(error)
    assert result_json is None
    assert updates == [("job-1", error)]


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

    async def _reap_stale_executions(*, lane):
        return 0

    async def _claim_due_jobs(_tenant_id, *, lane):
        return [
            {
                "id": "job-1",
                "job_type": "demo",
                "config_json": {},
                "execution_id": "exec-1",
                "execution_key": "job-1:2026-06-10T12:00:00+00:00",
            }
        ]

    scheduled_job_registry.register_job_handler("demo", _handler)
    monkeypatch.setattr(scheduled_job_worker, "HANDLER_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(scheduled_job_worker, "tenant_context", lambda _tenant_id: _FakeTenantContext())
    monkeypatch.setattr(scheduled_job_worker, "reap_stale_executions", _reap_stale_executions)
    monkeypatch.setattr(
        scheduled_job_worker,
        "execution_store",
        replace(
            scheduled_job_worker.execution_store,
            claim_due_jobs=_claim_due_jobs,
            mark_execution_started=_mark_execution_started,
            complete_execution=_complete_execution,
            update_job_after_run=_update_job_after_run,
        ),
    )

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

    def begin(self):
        return _FakeTransaction(self)


async def test_reap_stale_executions_marks_orphaned_running_rows_failed(monkeypatch):
    scheduled_job_worker = _load_scheduled_job_worker()
    session = _FakeReapSession()

    monkeypatch.setattr(scheduled_job_worker, "tenant_write_scope", _owned_scope(lambda: _FakeSessionContext(session)))

    stale_after_seconds = 60
    stale_queued_after_seconds = 180
    assert stale_after_seconds != scheduled_job_worker.HANDLER_TIMEOUT_SECONDS

    reaped = await scheduled_job_worker.reap_stale_executions(
        lane=scheduled_job_worker.ScheduledJobLane.GENERAL,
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
    assert "tenant_id" not in session.params[0] and "tenant_id" not in session.statements[0]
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

    def begin(self):
        return _FakeTransaction(self)


async def test_mark_execution_started_transitions_queued_claim_to_running(monkeypatch):
    scheduled_job_worker = _load_scheduled_job_worker()
    session = _FakeStartSession()

    monkeypatch.setattr(scheduled_job_worker, "tenant_write_scope", _owned_scope(lambda: _FakeSessionContext(session)))

    started = await scheduled_job_worker._mark_execution_started("exec-1")

    assert started is True
    assert session.committed is True
    assert "SET status = 'running', started_at = now()" in session.statements[0]
    assert "status = 'queued'" in session.statements[0]
    assert session.params[0] == {"id": "exec-1"}


async def test_poll_tenant_runs_handler_as_tenant_service_principal(monkeypatch):
    """Handlers execute under a tenant-scoped service principal (so warehouse
    GraphQL authenticates), the DB-routing tenant survives for the bookkeeping
    writes, and the tool-context is restored once the job finishes."""
    scheduled_job_worker = _load_scheduled_job_worker()
    from agentflow_core.context.tool_context import clear_context, get_auth_principal, get_tenant_id
    from agentflow_core.database.connection import get_current_tenant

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

    async def _reap_stale_executions(*, lane):
        return 0

    async def _claim_due_jobs(_tenant_id, *, lane):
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

    scheduled_job_registry.register_job_handler("demo-svc", _handler)
    # Use the REAL connection.tenant_context (it only sets a contextvar, no DB) so the
    # DB-routing tenant is actually established — otherwise this can't catch a scope
    # that wrongly drops it.
    monkeypatch.setattr(scheduled_job_worker, "reap_stale_executions", _reap_stale_executions)
    monkeypatch.setattr(
        scheduled_job_worker,
        "execution_store",
        replace(
            scheduled_job_worker.execution_store,
            claim_due_jobs=_claim_due_jobs,
            mark_execution_started=_mark_execution_started,
            complete_execution=_complete_execution,
            update_job_after_run=_update_job_after_run,
        ),
    )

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


async def test_reused_worker_rebinds_each_tenant_and_restores_context_after_cancellation(monkeypatch):
    """A long-lived poller must not carry one tenant into the next job.

    The cancellation leg is load-bearing: rolling shutdowns and handler
    timeouts unwind through BaseException rather than the ordinary error path.
    """
    scheduled_job_worker = _load_scheduled_job_worker()
    from agentflow_core.context.tool_context import clear_context, get_auth_principal, get_tenant_id
    from agentflow_core.database.connection import get_current_tenant

    clear_context()
    observed: list[tuple[str, str | None, str | None, str | None]] = []
    tenant_a_started = asyncio.Event()

    async def _handler(tenant_id, _config):
        principal = get_auth_principal()
        observed.append(
            (
                tenant_id,
                get_tenant_id(),
                get_current_tenant(),
                principal.tenant_name if principal else None,
            )
        )
        if tenant_id == "tenant-a":
            tenant_a_started.set()
            await asyncio.Future()
        return {"ok": True}

    async def _claim_due_jobs(tenant_id, *, lane):
        del lane
        return [
            {
                "id": f"job-{tenant_id}",
                "job_type": "isolation-reuse",
                "config_json": {},
                "execution_id": f"exec-{tenant_id}",
                "execution_key": f"job-{tenant_id}:2026-09-10T00:00:00+00:00",
            }
        ]

    scheduled_job_registry.register_job_handler("isolation-reuse", _handler)
    monkeypatch.setattr(scheduled_job_worker, "reap_stale_executions", AsyncMock(return_value=0))
    monkeypatch.setattr(
        scheduled_job_worker,
        "execution_store",
        replace(
            scheduled_job_worker.execution_store,
            claim_due_jobs=_claim_due_jobs,
            mark_execution_started=AsyncMock(return_value=True),
            complete_execution=AsyncMock(),
            update_job_after_run=AsyncMock(),
        ),
    )

    cancelled_context: list[tuple[str | None, str | None, str | None]] = []

    async def _poll_and_capture_restored_context() -> None:
        try:
            await scheduled_job_worker.poll_tenant("tenant-a")
        except asyncio.CancelledError:
            principal = get_auth_principal()
            cancelled_context.append(
                (
                    get_tenant_id(),
                    get_current_tenant(),
                    principal.tenant_name if principal else None,
                )
            )
            raise

    tenant_a_poll = asyncio.create_task(_poll_and_capture_restored_context())
    await tenant_a_started.wait()
    tenant_a_poll.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tenant_a_poll
    assert cancelled_context == [(None, None, None)]

    await scheduled_job_worker.poll_tenant("tenant-b")

    assert observed == [
        ("tenant-a", "tenant-a", "tenant-a", "tenant-a"),
        ("tenant-b", "tenant-b", "tenant-b", "tenant-b"),
    ]
    clear_context()


async def test_concurrent_tenant_polls_keep_task_local_principals(monkeypatch):
    scheduled_job_worker = _load_scheduled_job_worker()
    from agentflow_core.context.tool_context import clear_context, get_auth_principal, get_tenant_id
    from agentflow_core.database.connection import get_current_tenant

    clear_context()
    both_started = asyncio.Event()
    arrivals = 0
    observed: dict[str, tuple[str | None, str | None, str | None]] = {}

    async def _handler(tenant_id, _config):
        nonlocal arrivals
        arrivals += 1
        if arrivals == 2:
            both_started.set()
        await both_started.wait()
        await asyncio.sleep(0)
        principal = get_auth_principal()
        observed[tenant_id] = (
            get_tenant_id(),
            get_current_tenant(),
            principal.tenant_name if principal else None,
        )
        return {"ok": True}

    async def _claim_due_jobs(tenant_id, *, lane):
        del lane
        return [
            {
                "id": f"job-{tenant_id}",
                "job_type": "isolation-concurrent",
                "config_json": {},
                "execution_id": f"exec-{tenant_id}",
                "execution_key": f"job-{tenant_id}:2026-09-10T00:00:00+00:00",
            }
        ]

    scheduled_job_registry.register_job_handler("isolation-concurrent", _handler)
    monkeypatch.setattr(scheduled_job_worker, "reap_stale_executions", AsyncMock(return_value=0))
    monkeypatch.setattr(
        scheduled_job_worker,
        "execution_store",
        replace(
            scheduled_job_worker.execution_store,
            claim_due_jobs=_claim_due_jobs,
            mark_execution_started=AsyncMock(return_value=True),
            complete_execution=AsyncMock(),
            update_job_after_run=AsyncMock(),
        ),
    )

    await asyncio.gather(
        scheduled_job_worker.poll_tenant("tenant-a"),
        scheduled_job_worker.poll_tenant("tenant-b"),
    )

    assert observed == {
        "tenant-a": ("tenant-a", "tenant-a", "tenant-a"),
        "tenant-b": ("tenant-b", "tenant-b", "tenant-b"),
    }
    clear_context()
