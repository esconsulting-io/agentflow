from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from scripts import audit_workload_readiness as audit


def _report(**overrides: object) -> audit.TenantWorkloadReadiness:
    values: dict[str, object] = {
        "tenant": "tenant-a",
        "openrouter_configured": True,
        "native_integration_configured": True,
        "native_integration_ok": True,
        "native_integration_error": None,
        "due_scheduled_jobs": 0,
        "oldest_scheduled_job_at": None,
        "active_scheduled_executions": 0,
        "claimable_outbox_entries": 0,
        "oldest_outbox_entry_at": None,
    }
    values.update(overrides)
    return audit.TenantWorkloadReadiness(**values)  # type: ignore[arg-type]


def test_require_empty_fails_on_each_replayable_workload_class() -> None:
    report = _report(due_scheduled_jobs=2, active_scheduled_executions=3, claimable_outbox_entries=5)

    failures = audit.audit_failures(
        [report],
        require_openrouter=True,
        native_integration_id="snowflake",
        backlog_policy="require-empty",
    )

    assert failures == ["tenant-a: 10 replayable workload entries require review"]


@pytest.mark.parametrize("policy", ["report-only", "reviewed-existing"])
def test_reviewed_backlog_is_reported_without_blocking(policy: audit.BacklogPolicy) -> None:
    report = _report(due_scheduled_jobs=2, active_scheduled_executions=3, claimable_outbox_entries=5)

    assert (
        audit.audit_failures(
            [report],
            require_openrouter=True,
            native_integration_id="snowflake",
            backlog_policy=policy,
        )
        == []
    )


def test_missing_openrouter_and_failed_configured_native_integration_block() -> None:
    failures = audit.audit_failures(
        [_report(openrouter_configured=False, native_integration_ok=False)],
        require_openrouter=True,
        native_integration_id="snowflake",
        backlog_policy="report-only",
    )

    assert failures == [
        "tenant-a: no approved OpenRouter credential is resolvable",
        "tenant-a: configured snowflake authentication failed",
    ]


def test_unconfigured_native_integration_is_not_treated_as_broken() -> None:
    report = _report(native_integration_configured=False, native_integration_ok=None)

    assert (
        audit.audit_failures(
            [report],
            require_openrouter=False,
            native_integration_id="snowflake",
            backlog_policy="report-only",
        )
        == []
    )


@pytest.mark.asyncio
async def test_audit_tenant_uses_one_backlog_query_and_tests_only_configured_integration(monkeypatch) -> None:
    llm_service = SimpleNamespace(get_api_key=AsyncMock(return_value="approved-key"))
    provisioner = SimpleNamespace(
        get_state=AsyncMock(return_value=SimpleNamespace(availability=SimpleNamespace(configured=True))),
        test_connection=AsyncMock(
            return_value=SimpleNamespace(ok=False, error="JWT failed api_key=super-secret-value")
        ),
    )
    backlog = {
        "due_scheduled_jobs": 2,
        "oldest_scheduled_job_at": datetime(2026, 8, 10, tzinfo=UTC),
        "active_scheduled_executions": 3,
        "claimable_outbox_entries": 5,
        "oldest_outbox_entry_at": datetime(2026, 8, 9, tzinfo=UTC),
        "future_scheduled_jobs": 1,
        "scope_snapshot_inventory": audit.ScopeSnapshotInventory(),
    }
    read_backlog = AsyncMock(return_value=backlog)
    monkeypatch.setattr(audit, "get_tenant_llm_service", lambda: llm_service)
    monkeypatch.setattr(audit.native_integration_provisioner_registry, "require", lambda _provider_id: provisioner)
    monkeypatch.setattr(audit, "_read_backlog", read_backlog)

    report = await audit.audit_tenant(
        "tenant-a",
        require_openrouter=True,
        native_integration_id="snowflake",
    )

    llm_service.get_api_key.assert_awaited_once_with("tenant-a", "openrouter")
    provisioner.get_state.assert_awaited_once_with("tenant-a")
    provisioner.test_connection.assert_awaited_once_with("tenant-a")
    read_backlog.assert_awaited_once_with("tenant-a")
    assert report.openrouter_configured is True
    assert report.native_integration_ok is False
    assert "super-secret-value" not in (report.native_integration_error or "")
    assert report.backlog_count == 10


@pytest.mark.asyncio
async def test_audit_tenant_skips_native_connection_test_when_not_configured(monkeypatch) -> None:
    provisioner = SimpleNamespace(
        get_state=AsyncMock(return_value=SimpleNamespace(availability=SimpleNamespace(configured=False))),
        test_connection=AsyncMock(),
    )
    monkeypatch.setattr(audit.native_integration_provisioner_registry, "require", lambda _provider_id: provisioner)
    monkeypatch.setattr(
        audit,
        "_read_backlog",
        AsyncMock(
            return_value={
                "due_scheduled_jobs": 0,
                "oldest_scheduled_job_at": None,
                "active_scheduled_executions": 0,
                "claimable_outbox_entries": 0,
                "oldest_outbox_entry_at": None,
                "future_scheduled_jobs": 0,
                "scope_snapshot_inventory": audit.ScopeSnapshotInventory(),
            }
        ),
    )

    await audit.audit_tenant("tenant-a", require_openrouter=False, native_integration_id="snowflake")

    provisioner.test_connection.assert_not_awaited()


@pytest.mark.asyncio
async def test_audit_workloads_disposes_database_pools_after_every_tenant_attempt(monkeypatch) -> None:
    audit_tenant = AsyncMock(side_effect=[_report(tenant="tenant-a"), RuntimeError("connection capacity exhausted")])
    close_database = AsyncMock()
    monkeypatch.setattr(audit, "audit_tenant", audit_tenant)
    monkeypatch.setattr(audit, "close_database", close_database)

    with pytest.raises(RuntimeError, match="connection capacity exhausted"):
        await audit.audit_workloads(
            tenants=["tenant-a", "tenant-b"],
            require_openrouter=True,
            native_integration_id="snowflake",
        )

    assert audit_tenant.await_args_list == [
        call("tenant-a", require_openrouter=True, native_integration_id="snowflake"),
        call("tenant-b", require_openrouter=True, native_integration_id="snowflake"),
    ]
    assert close_database.await_count == 2
