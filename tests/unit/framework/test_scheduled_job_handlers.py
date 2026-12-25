"""Offline tests for scheduled job handlers.

Mocks the underlying tool and the account-iteration helper — no DB, no LLM,
no real API calls.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from importlib import import_module
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call

import pytest

from agentflow_core.workers import scheduled_job_catalog, scheduled_job_handlers as handlers
from tests.fixtures.process_settings import configure_process_settings

_TENANT_ID = "tenant-7"


class _FakeResult:
    def __init__(self, rowcount: int | None) -> None:
        self.rowcount = rowcount


class _FakeSession:
    def __init__(self, rowcounts: list[int | None]) -> None:
        self._rowcounts = rowcounts
        self.statements: list[tuple[str, dict[str, Any] | None]] = []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    def begin(self) -> _FakeSession:
        return self

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        self.statements.append((str(statement), params))
        return _FakeResult(self._rowcounts.pop(0))


def _install_session(monkeypatch: pytest.MonkeyPatch, fake_session: _FakeSession) -> None:
    """Every owned transaction the handlers open runs on ``fake_session``."""

    @asynccontextmanager
    async def _tenant_write_scope(caller_session: Any):
        assert caller_session is None
        async with fake_session, fake_session.begin():
            yield fake_session

    monkeypatch.setattr(handlers, "tenant_write_scope", _tenant_write_scope)


@pytest.mark.asyncio
async def test_sleep_time_recovery_defaults_to_the_scan_ceiling_and_rejects_a_malformed_one(monkeypatch):
    """Fails when a malformed ``scan_limit`` is coerced instead of rejected at the boundary."""
    from agentflow_core import maintenance_progress
    from agentflow_core.config import settings

    monkeypatch.setattr(settings.settings, "AGENTFLOW_SLEEP_TIME_ENABLED", True)
    monkeypatch.setattr(settings.settings, "AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED", True)
    select = AsyncMock(return_value=[])
    monkeypatch.setattr(maintenance_progress, "select_pending_maintenance", select)

    assert await handlers.handle_sleep_time_memory_recovery(_TENANT_ID, {}) == {"scheduled": 0}
    assert select.await_args.kwargs["limit"] == handlers.SLEEP_TIME_RECOVERY_SCAN_LIMIT

    for invalid in (0, -1, True, "50", 25.0):
        with pytest.raises(ValueError, match="scan_limit must be a positive integer"):
            await handlers.handle_sleep_time_memory_recovery(_TENANT_ID, {"scan_limit": invalid})


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["paused", "recovery_paused", "pricing_blocked"])
async def test_sleep_time_containment_prevents_recovery_work(monkeypatch, reason):
    from agentflow_core import maintenance_progress
    from agentflow_core.config import settings
    from agentflow_core.memory import sleep_time

    monkeypatch.setattr(settings.settings, "AGENTFLOW_SLEEP_TIME_ENABLED", reason != "paused")
    monkeypatch.setattr(settings.settings, "AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED", reason != "recovery_paused")
    monkeypatch.setattr(
        sleep_time._local, "pricing_blocked_tenants", {_TENANT_ID} if reason == "pricing_blocked" else set()
    )
    select = AsyncMock()
    monkeypatch.setattr(maintenance_progress, "select_pending_maintenance", select)
    scheduled = Mock()
    monkeypatch.setattr(sleep_time, "schedule_maintenance_recovery", scheduled)

    assert await handlers.handle_sleep_time_memory_recovery(_TENANT_ID, {}) == {"scheduled": 0}
    select.assert_not_awaited()
    scheduled.assert_not_called()


@pytest.mark.asyncio
async def test_system_kb_reindex_enqueues_durable_batch_work(monkeypatch):
    from agentflow_core.batch import system_kb_reindex_job

    enqueue = AsyncMock(
        return_value=system_kb_reindex_job.SystemKBReindexSubmission(
            job_id="system_kb_reindex_123",
            status="queued",
            deduplicated=False,
        )
    )
    monkeypatch.setattr(system_kb_reindex_job, "enqueue_system_kb_reindex", enqueue)

    result = await handlers.handle_system_kb_reindex(_TENANT_ID, {})

    enqueue.assert_awaited_once_with(tenant_id=_TENANT_ID, force_rebuild=False)
    assert result == {
        "batch_job_id": "system_kb_reindex_123",
        "batch_job_status": "queued",
        "deduplicated": False,
    }


@pytest.mark.asyncio
async def test_system_kb_reindex_reports_active_job_deduplication(monkeypatch):
    from agentflow_core.batch import system_kb_reindex_job

    enqueue = AsyncMock(
        return_value=system_kb_reindex_job.SystemKBReindexSubmission(
            job_id="system_kb_reindex_active",
            status="processing",
            deduplicated=True,
        )
    )
    monkeypatch.setattr(system_kb_reindex_job, "enqueue_system_kb_reindex", enqueue)

    result = await handlers.handle_system_kb_reindex(_TENANT_ID, {"force_rebuild": True})

    enqueue.assert_awaited_once_with(tenant_id=_TENANT_ID, force_rebuild=True)
    assert result["deduplicated"] is True
    assert result["batch_job_status"] == "processing"


@pytest.mark.asyncio
async def test_system_kb_reindex_rejects_non_boolean_force_rebuild() -> None:
    with pytest.raises(ValueError, match="force_rebuild must be a boolean"):
        await handlers.handle_system_kb_reindex(_TENANT_ID, {"force_rebuild": "true"})


def test_system_kb_reindex_keeps_the_weekly_utc_schedule() -> None:
    spec = next(
        spec for spec in scheduled_job_catalog.DEFAULT_SCHEDULED_JOBS if spec["job_type"] == "system_kb_reindex"
    )

    assert spec == {"job_type": "system_kb_reindex", "schedule": "0 6 * * 0", "timezone": "UTC"}


@pytest.mark.asyncio
async def test_extension_scheduled_job_specs_and_handlers_compose_deterministically():
    from agentflow_core.extensions import register_scheduled_job
    from agentflow_core.extensions.contributions import extension_contribution_registry
    from agentflow_core.workers import scheduled_job_worker

    async def z_handler(_tenant_id: str, _config: dict[str, object]) -> dict[str, object]:
        return {"processed": 0}

    async def a_handler(_tenant_id: str, _config: dict[str, object]) -> dict[str, object]:
        return {"processed": 0}

    snapshot = extension_contribution_registry.snapshot()
    handler_snapshot = dict(scheduled_job_worker.job_handlers)
    scheduled_job_worker.job_handlers.clear()
    try:
        register_scheduled_job("z_customer_refresh", schedule="0 9 * * *", timezone="UTC", handler=z_handler)
        register_scheduled_job("a_customer_refresh", schedule="0 8 * * *", timezone="UTC", handler=a_handler)

        specs = scheduled_job_catalog.get_scheduled_job_specs()
        handlers.register_all_handlers()

        assert [spec["job_type"] for spec in specs[-2:]] == ["a_customer_refresh", "z_customer_refresh"]
        assert scheduled_job_worker.job_handlers["a_customer_refresh"] is a_handler
        assert scheduled_job_worker.job_handlers["z_customer_refresh"] is z_handler
        assert await scheduled_job_worker.job_handlers["a_customer_refresh"]("tenant-a", {}) == {"processed": 0}
    finally:
        scheduled_job_worker.job_handlers.clear()
        scheduled_job_worker.job_handlers.update(handler_snapshot)
        extension_contribution_registry.restore(snapshot)


@pytest.mark.parametrize("job_type", ["llm_request_snapshot_reaper", "conversation_topics"])
def test_extension_scheduled_jobs_cannot_replace_builtins(monkeypatch: pytest.MonkeyPatch, job_type):
    from agentflow_core.bootstrap.composition import validate_composition
    from agentflow_core.extensions import ExtensionContributionError, register_scheduled_job
    from agentflow_core.extensions.contributions import extension_contribution_registry
    from agentflow_core.workers import scheduled_job_worker

    async def replacement(_tenant_id: str, _config: dict[str, object]) -> dict[str, object]:
        return {"processed": 0}

    snapshot = extension_contribution_registry.snapshot()
    handler_snapshot = dict(scheduled_job_worker.job_handlers)
    try:
        register_scheduled_job(job_type, schedule="0 8 * * *", timezone="UTC", handler=replacement)

        with pytest.raises(ExtensionContributionError, match=f"collide.*{job_type}"):
            scheduled_job_catalog.get_scheduled_job_specs()
        with pytest.raises(ExtensionContributionError, match=f"collide.*{job_type}"):
            handlers.register_all_handlers()

        integration_manifests = import_module("agentflow_core.integrations.manifests")
        integration_probes = import_module("agentflow_core.integrations.probes")
        artifact_defaults = import_module("agentflow_core.artifacts.defaults")
        monkeypatch.setattr(extension_contribution_registry, "validate_agent_tool_defaults", lambda **_kwargs: None)
        monkeypatch.setattr(integration_manifests, "validate_integration_manifest_agent_bindings", lambda _agents: None)
        monkeypatch.setattr(integration_probes, "validate_integration_probe_bindings", lambda: None)
        monkeypatch.setattr(artifact_defaults, "load_artifact_defaults", lambda **_kwargs: [])
        with pytest.raises(ExtensionContributionError, match=f"collide.*{job_type}"):
            validate_composition({})
    finally:
        scheduled_job_worker.job_handlers.clear()
        scheduled_job_worker.job_handlers.update(handler_snapshot)
        extension_contribution_registry.restore(snapshot)


def test_positive_int_config_honors_defaults_and_rejects_invalid():
    class RetentionDays(int):
        pass

    assert handlers._positive_int_config({}, "retention_days", 30) == 30
    assert handlers._positive_int_config({"retention_days": 14}, "retention_days", 30) == 14
    assert handlers._positive_int_config({"retention_days": RetentionDays(14)}, "retention_days", 30) == 14

    for invalid_value in (0, -1, True, "14"):
        with pytest.raises(ValueError, match="retention_days must be a positive integer"):
            handlers._positive_int_config({"retention_days": invalid_value}, "retention_days", 30)


@pytest.mark.asyncio
async def test_agent_lab_trace_phase_reaper_deletes_old_phase_rows_and_orphan_blobs(monkeypatch):
    fake_session = _FakeSession([2, 1, 3])

    _install_session(monkeypatch, fake_session)

    result = await handlers.handle_agent_lab_trace_phase_reaper(_TENANT_ID, {"retention_days": 14})

    assert result == {
        "deleted_parts": 2,
        "deleted_orphan_payloads": 1,
        "deleted_blobs": 3,
        "backlog_may_remain": False,
    }
    assert len(fake_session.statements) == 3
    assert "DELETE FROM conversation_parts" in fake_session.statements[0][0]
    assert "origin_type = 'agent_lab'" not in fake_session.statements[0][0]
    assert "phase_request" in fake_session.statements[0][0]
    assert "phase_response" in fake_session.statements[0][0]
    assert fake_session.statements[0][1] == {"days": 14, "limit": handlers._REAP_BATCH_SIZE}
    assert "DELETE FROM agent_lab_trace_phase_payloads" in fake_session.statements[1][0]
    assert "DELETE FROM agent_lab_trace_phase_blobs" in fake_session.statements[2][0]


@pytest.mark.asyncio
async def test_llm_request_snapshot_reaper_deletes_in_bounded_batches_before_sweeping_blobs(monkeypatch):
    """Fails when the snapshot delete runs as one unbounded statement or the blob sweep runs before it finishes."""
    batch = handlers._REAP_BATCH_SIZE
    fake_session = _FakeSession([batch, 5, 0])
    _install_session(monkeypatch, fake_session)

    result = await handlers.handle_llm_request_snapshot_reaper(_TENANT_ID, {"retention_days": 30})

    assert result == {"deleted_snapshots": batch + 5, "deleted_blobs": 0, "backlog_may_remain": False}
    statements = [sql for sql, _params in fake_session.statements]
    assert ["DELETE FROM llm_request_snapshots" in sql for sql in statements] == [True, True, False]
    assert "DELETE FROM llm_request_blobs" in statements[2]
    assert all("LIMIT :limit" in sql and "SKIP LOCKED" in sql for sql in statements)
    assert [params for _sql, params in fake_session.statements] == [
        {"days": 30, "limit": batch},
        {"days": 30, "limit": batch},
        {"days": 30, "slack_seconds": handlers.BLOB_REAP_SLACK.total_seconds(), "limit": batch},
    ]


@pytest.mark.asyncio
async def test_llm_request_snapshot_reaper_signals_backlog_at_the_run_limit(monkeypatch):
    """Fails when a run past its row ceiling keeps deleting or hides that backlog remains."""
    fake_session = _FakeSession([2, 2, 1])
    _install_session(monkeypatch, fake_session)

    result = await handlers.handle_llm_request_snapshot_reaper(_TENANT_ID, {"reap_batch_size": 2, "reap_run_limit": 4})

    assert result == {"deleted_snapshots": 4, "deleted_blobs": 1, "backlog_may_remain": True}


async def test_provider_reconciliation_refuses_shared_accounts_and_tenant_supplied_scope(tmp_path, monkeypatch):
    from agentflow_core.workers.provider_cost_reconciliation import reconcile_daily_provider_costs

    mapping = tmp_path / "scopes.json"
    mapping.write_text(
        '[{"tenant":"one","provider":"openai","billing_scope_id":"a","provider_scope":"project"},'
        '{"tenant":"two","provider":"openai","billing_scope_id":"b","provider_scope":"project"}]'
    )
    configure_process_settings(monkeypatch, AGENTFLOW_BILLING_RECONCILIATION_SCOPES_FILE=str(mapping))
    with pytest.raises(ValueError, match="exactly one"):
        await reconcile_daily_provider_costs("one", {})
    with pytest.raises(ValueError, match="installation-owned"):
        await reconcile_daily_provider_costs("one", {"provider_scope": "project"})


def test_default_scheduled_jobs_cover_all_registered_handlers():
    from agentflow_core.workers import scheduled_job_worker

    scheduled_job_worker.job_handlers.clear()
    handlers.register_all_handlers()

    seeded_types = {spec["job_type"] for spec in scheduled_job_catalog.get_scheduled_job_specs()}
    # Optional topics dispatch is registered, but only its settings may create
    # or enable its job. Generic catalog seeding/repair must leave it alone.
    assert "conversation_topics" not in seeded_types
    assert seeded_types | scheduled_job_catalog.FEATURE_SCHEDULED_JOB_TYPES == set(
        scheduled_job_worker.job_handlers.keys()
    )


@pytest.mark.asyncio
async def test_runtime_scope_policy_snapshot_reaper_runs_through_scheduled_lifecycle(monkeypatch):
    cleanup_expired = AsyncMock(side_effect=[1000, 7])
    service = SimpleNamespace(cleanup_expired=cleanup_expired)
    monkeypatch.setattr(handlers, "RuntimeScopePolicySnapshotService", lambda: service)
    monkeypatch.setattr(handlers, "RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE", 1000)
    monkeypatch.setattr(handlers, "RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_RUN_LIMIT", 10_000)

    result = await handlers.handle_runtime_scope_policy_snapshot_reaper(_TENANT_ID, {})

    assert result == {"deleted_snapshots": 1007, "batches": 2, "backlog_may_remain": False}
    assert cleanup_expired.await_args_list == [
        call(tenant_name=_TENANT_ID, limit=1000),
        call(tenant_name=_TENANT_ID, limit=1000),
    ]
    assert any(
        spec["job_type"] == "runtime_scope_policy_snapshot_reaper"
        and spec["schedule"] == "15 4 * * *"
        and spec["timezone"] == "UTC"
        for spec in scheduled_job_catalog.DEFAULT_SCHEDULED_JOBS
    )


@pytest.mark.asyncio
async def test_runtime_scope_policy_snapshot_reaper_stops_at_run_ceiling_and_signals_backlog(monkeypatch):
    cleanup_expired = AsyncMock(side_effect=[1000, 1000, 500])
    service = SimpleNamespace(cleanup_expired=cleanup_expired)
    monkeypatch.setattr(handlers, "RuntimeScopePolicySnapshotService", lambda: service)
    monkeypatch.setattr(handlers, "RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE", 1000)
    monkeypatch.setattr(handlers, "RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_RUN_LIMIT", 2500)

    result = await handlers.handle_runtime_scope_policy_snapshot_reaper(_TENANT_ID, {})

    assert result == {"deleted_snapshots": 2500, "batches": 3, "backlog_may_remain": True}
    assert [entry.kwargs["limit"] for entry in cleanup_expired.await_args_list] == [1000, 1000, 500]


@pytest.mark.asyncio
async def test_scheduled_job_execution_reaper_keeps_running_rows_and_each_jobs_latest_failure(monkeypatch):
    """Fails when the reaper can touch queued/running rows or every failure of a job, or names a dropped column."""
    fake_session = _FakeSession([3])
    _install_session(monkeypatch, fake_session)

    result = await handlers.handle_scheduled_job_execution_reaper(_TENANT_ID, {"retention_days": 3})

    assert result == {"deleted_executions": 3, "retention_days": 3, "backlog_may_remain": False}
    [(sql, params)] = fake_session.statements
    assert "DELETE FROM scheduled_job_executions" in sql
    assert "x.status IN ('completed', 'failed')" in sql
    assert "DISTINCT ON (job_id)" in sql and "NOT IN (SELECT id FROM latest_failure)" in sql
    # scheduled_job_executions has no tenant_id since 0479: the tenant database is the tenant.
    assert "tenant_id" not in sql
    assert params == {"days": 3, "limit": handlers._REAP_BATCH_SIZE}


@pytest.mark.asyncio
async def test_slack_event_receipt_reaper_only_deletes_settled_receipts(monkeypatch):
    fake_session = _FakeSession([0])
    _install_session(monkeypatch, fake_session)

    result = await handlers.handle_slack_event_receipt_reaper(_TENANT_ID, {})

    assert result["deleted_receipts"] == 0 and result["retention_days"] == 7
    [(sql, _params)] = fake_session.statements
    assert "processing_status IN ('processed', 'failed', 'ignored')" in sql


@pytest.mark.asyncio
async def test_client_request_fence_reaper_deletes_closed_admissions_before_empty_fences(monkeypatch):
    """Fails when fences go first (their admissions reference them) or open admissions age out."""
    fake_session = _FakeSession([2, 1])
    _install_session(monkeypatch, fake_session)

    result = await handlers.handle_client_request_fence_reaper(_TENANT_ID, {})

    assert result == {"deleted_admissions": 2, "deleted_fences": 1, "retention_days": 7, "backlog_may_remain": False}
    (admissions_sql, _), (fences_sql, _) = fake_session.statements
    assert "DELETE FROM client_request_execution_admissions" in admissions_sql
    assert "a.drained_at IS NOT NULL OR a.producer_recovered_at IS NOT NULL" in admissions_sql
    assert "f.stop_requested_at IS NULL OR a.stop_confirmed_at IS NOT NULL" in admissions_sql
    assert "DELETE FROM client_request_cancellation_fences" in fences_sql
    assert "NOT EXISTS (SELECT 1 FROM client_request_execution_admissions" in fences_sql
