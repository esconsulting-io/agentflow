"""Offline tests for scheduled job handlers.

Mocks the underlying tool and the account-iteration helper — no DB, no LLM,
no real API calls.
"""

from __future__ import annotations

from importlib import import_module
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call

import pytest

from framework.workers import scheduled_job_handlers as handlers

pytestmark = [pytest.mark.unit, pytest.mark.fast]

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


@pytest.mark.asyncio
async def test_sleep_time_recovery_schedules_only_the_pending_conversations_it_was_given(monkeypatch):
    """Fails when a tick requeues conversations the pending query did not return.

    Also fails when the settle delay or the operator scan limit stops reaching
    the selection query, which is what bounds what one tick may dispatch.
    """
    from config import settings
    from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
    from framework.memory import maintenance_progress
    from framework.memory.maintenance_progress import PendingMaintenance
    from framework.memory.sleep_time import CREATION_DELAY_SECONDS

    monkeypatch.setattr(settings, "AGENTFLOW_SLEEP_TIME_ENABLED", True)
    monkeypatch.setattr(settings, "AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED", True)

    selections: list[dict[str, int]] = []
    scope_snapshot = RuntimeScopeSnapshot.from_payload(
        {
            "runtime_provider": "bridge",
            "runtime_scope_path": [{"provider": "bridge", "scopeType": "account", "scopeId": "account-1"}],
            "runtime_effective_config": {},
            "runtime_context": {"provider": "bridge"},
        }
    )
    assert scope_snapshot is not None

    async def fake_select(*, settle_delay_seconds: int, limit: int):  # noqa: ANN202
        selections.append({"settle_delay_seconds": settle_delay_seconds, "limit": limit})
        return [
            PendingMaintenance(
                conversation_id="conversation-1",
                user_id="user-1",
                agent_id="agent-1",
                runtime_scope_snapshot=scope_snapshot,
            ),
            PendingMaintenance(conversation_id="conversation-2", user_id="user-2", agent_id=None),
        ]

    scheduled: list[tuple[str, str, str, str | None, object]] = []

    def fake_schedule(conversation_id, user_id, tenant_id, agent_id, *, runtime_scope_snapshot):  # noqa: ANN001
        scheduled.append((conversation_id, user_id, tenant_id, agent_id, runtime_scope_snapshot))

    monkeypatch.setattr(maintenance_progress, "select_pending_maintenance", fake_select)
    monkeypatch.setattr("framework.memory.sleep_time.schedule_memory_creation", fake_schedule)

    result = await handlers.handle_sleep_time_memory_recovery(_TENANT_ID, {"scan_limit": 25})

    assert result == {"scheduled": 2}
    assert scheduled == [
        ("conversation-1", "user-1", _TENANT_ID, "agent-1", scope_snapshot),
        ("conversation-2", "user-2", _TENANT_ID, None, None),
    ]
    assert selections == [{"settle_delay_seconds": CREATION_DELAY_SECONDS, "limit": 25}]


@pytest.mark.asyncio
async def test_sleep_time_recovery_defaults_to_the_scan_ceiling_and_rejects_a_malformed_one(monkeypatch):
    """Fails when a malformed ``scan_limit`` is coerced instead of rejected at the boundary."""
    from config import settings
    from framework.memory import maintenance_progress

    monkeypatch.setattr(settings, "AGENTFLOW_SLEEP_TIME_ENABLED", True)
    monkeypatch.setattr(settings, "AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED", True)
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
    from config import settings
    from framework.memory import maintenance_progress, sleep_time

    monkeypatch.setattr(settings, "AGENTFLOW_SLEEP_TIME_ENABLED", reason != "paused")
    monkeypatch.setattr(settings, "AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED", reason != "recovery_paused")
    monkeypatch.setattr(sleep_time, "_pricing_blocked_tenants", {_TENANT_ID} if reason == "pricing_blocked" else set())
    select = AsyncMock()
    monkeypatch.setattr(maintenance_progress, "select_pending_maintenance", select)
    scheduled = Mock()
    monkeypatch.setattr(sleep_time, "schedule_memory_creation", scheduled)

    assert await handlers.handle_sleep_time_memory_recovery(_TENANT_ID, {}) == {"scheduled": 0}
    select.assert_not_awaited()
    scheduled.assert_not_called()


@pytest.mark.asyncio
async def test_system_kb_reindex_enqueues_durable_batch_work(monkeypatch):
    from framework.knowledge import system_kb_reindex_job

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
    from framework.knowledge import system_kb_reindex_job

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
    spec = next(spec for spec in handlers.DEFAULT_SCHEDULED_JOBS if spec["job_type"] == "system_kb_reindex")

    assert spec == {"job_type": "system_kb_reindex", "schedule": "0 6 * * 0", "timezone": "UTC"}


@pytest.mark.asyncio
async def test_extension_scheduled_job_specs_and_handlers_compose_deterministically():
    from framework.extensions import register_scheduled_job
    from framework.extensions.contributions import extension_contribution_registry
    from framework.workers import scheduled_job_worker

    async def z_handler(_tenant_id: str, _config: dict[str, object]) -> dict[str, object]:
        return {"processed": 0}

    async def a_handler(_tenant_id: str, _config: dict[str, object]) -> dict[str, object]:
        return {"processed": 0}

    snapshot = extension_contribution_registry.snapshot()
    handler_snapshot = dict(scheduled_job_worker._HANDLERS)
    scheduled_job_worker._HANDLERS.clear()
    try:
        register_scheduled_job("z_customer_refresh", schedule="0 9 * * *", timezone="UTC", handler=z_handler)
        register_scheduled_job("a_customer_refresh", schedule="0 8 * * *", timezone="UTC", handler=a_handler)

        specs = handlers.get_scheduled_job_specs()
        handlers.register_all_handlers()

        assert [spec["job_type"] for spec in specs[-2:]] == ["a_customer_refresh", "z_customer_refresh"]
        assert scheduled_job_worker._HANDLERS["a_customer_refresh"] is a_handler
        assert scheduled_job_worker._HANDLERS["z_customer_refresh"] is z_handler
        assert await scheduled_job_worker._HANDLERS["a_customer_refresh"]("tenant-a", {}) == {"processed": 0}
    finally:
        scheduled_job_worker._HANDLERS.clear()
        scheduled_job_worker._HANDLERS.update(handler_snapshot)
        extension_contribution_registry.restore(snapshot)


@pytest.mark.parametrize("job_type", ["llm_request_snapshot_reaper", "conversation_topics"])
def test_extension_scheduled_jobs_cannot_replace_builtins(monkeypatch: pytest.MonkeyPatch, job_type):
    from framework.bootstrap.composition import validate_composition
    from framework.extensions import ExtensionContributionError, register_scheduled_job
    from framework.extensions.contributions import extension_contribution_registry
    from framework.workers import scheduled_job_worker

    async def replacement(_tenant_id: str, _config: dict[str, object]) -> dict[str, object]:
        return {"processed": 0}

    snapshot = extension_contribution_registry.snapshot()
    handler_snapshot = dict(scheduled_job_worker._HANDLERS)
    try:
        register_scheduled_job(job_type, schedule="0 8 * * *", timezone="UTC", handler=replacement)

        with pytest.raises(ExtensionContributionError, match=f"collide.*{job_type}"):
            handlers.get_scheduled_job_specs()
        with pytest.raises(ExtensionContributionError, match=f"collide.*{job_type}"):
            handlers.register_all_handlers()

        tool_defaults = import_module("agents.tool_defaults")
        integration_manifests = import_module("framework.integrations.manifests")
        integration_probes = import_module("framework.integrations.probes")
        artifact_defaults = import_module("framework.artifacts.defaults")
        monkeypatch.setattr(tool_defaults, "validate_system_agent_tool_defaults", lambda _tools: None)
        monkeypatch.setattr(integration_manifests, "validate_integration_manifest_agent_bindings", lambda _agents: None)
        monkeypatch.setattr(integration_probes, "validate_integration_probe_bindings", lambda: None)
        monkeypatch.setattr(artifact_defaults, "load_artifact_defaults", lambda **_kwargs: [])
        with pytest.raises(ExtensionContributionError, match=f"collide.*{job_type}"):
            validate_composition({})
    finally:
        scheduled_job_worker._HANDLERS.clear()
        scheduled_job_worker._HANDLERS.update(handler_snapshot)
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

    monkeypatch.setattr(handlers, "get_async_session", lambda: fake_session)

    result = await handlers.handle_agent_lab_trace_phase_reaper(_TENANT_ID, {"retention_days": 14})

    assert result == {"deleted_parts": 2, "deleted_orphan_payloads": 1, "deleted_blobs": 3}
    assert len(fake_session.statements) == 3
    assert "DELETE FROM conversation_parts" in fake_session.statements[0][0]
    assert "origin_type = 'agent_lab'" not in fake_session.statements[0][0]
    assert "phase_request" in fake_session.statements[0][0]
    assert "phase_response" in fake_session.statements[0][0]
    assert fake_session.statements[0][1] == {"days": 14}
    assert "DELETE FROM agent_lab_trace_phase_payloads" in fake_session.statements[1][0]
    assert "DELETE FROM agent_lab_trace_phase_blobs" in fake_session.statements[2][0]


def test_default_scheduled_jobs_cover_all_registered_handlers():
    from framework.workers import scheduled_job_worker

    scheduled_job_worker._HANDLERS.clear()
    handlers.register_all_handlers()

    seeded_types = {spec["job_type"] for spec in handlers.get_scheduled_job_specs()}
    # Optional topics dispatch is registered, but only its settings may create
    # or enable its job. Generic catalog seeding/repair must leave it alone.
    assert "conversation_topics" not in seeded_types
    assert seeded_types | {"conversation_topics"} == set(scheduled_job_worker._HANDLERS.keys())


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
        for spec in handlers.DEFAULT_SCHEDULED_JOBS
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
