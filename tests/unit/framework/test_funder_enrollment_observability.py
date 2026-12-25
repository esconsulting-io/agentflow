"""Enrollment outcome is observable without changing independent recovery work."""

import asyncio
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.budget.initialization_status import BudgetInitializationStatus
from agentflow_core.budget.policy_initialization import BudgetPolicyInitializationConflict
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.workers import funder_recovery_worker as worker


@pytest.mark.parametrize(
    ("phase", "failure"),
    [
        ("enrollment", None),
        ("enrollment", AuthorityUnavailable("pending accounting")),
        ("enrollment", BudgetPolicyInitializationConflict("retained version without pointer")),
        ("enrollment", RuntimeError("password=secret123")),
        ("retirement", AuthorityUnavailable("password=secret123")),
        ("retirement", PermissionError("password=secret123")),
        ("retirement", RuntimeError("password=secret123")),
    ],
)
async def test_failed_recovery_phase_does_not_stop_independent_work(monkeypatch, phase, failure):
    enrollment = AsyncMock(return_value="existing")
    if phase == "enrollment" and failure:
        enrollment.side_effect = failure
    rollover = AsyncMock(return_value={"rolled_over": 0})
    reconcile = AsyncMock(return_value={"checked": 1})
    metric = MagicMock()
    monkeypatch.setattr(worker, "reconcile_missing_tenant_budget", enrollment)
    monkeypatch.setattr(worker, "roll_over_due_funders", rollover)
    monkeypatch.setattr(worker, "reconcile_due_funders", reconcile)
    retirement = AsyncMock(return_value="idle")
    if phase == "retirement":
        retirement.side_effect = failure
    monkeypatch.setattr(worker, "retire_due_funder_generations", retirement)
    monkeypatch.setattr(worker, "retire_closed_funder_receipts", AsyncMock(return_value="idle"))
    monkeypatch.setattr(worker, "reconcile_requested_funders", AsyncMock(return_value={}))
    monkeypatch.setattr(worker, "safe_increment", metric)
    monkeypatch.setattr(worker, "reconcile_user_counters", AsyncMock(return_value=True))
    monkeypatch.setattr(worker, "reconcile_run_counters", AsyncMock(return_value=True))
    monkeypatch.setattr(
        worker, "resolve_tenant_budget_context", AsyncMock(return_value=tenant_budget_context("qa-tenant"))
    )
    status = BudgetInitializationStatus(
        "qa-tenant",
        "test",
        "a" * 64,
        "default",
        date(2026, 10, 1),
        "present",
        "active",
        "unavailable",
        "live_unavailable",
    )
    monkeypatch.setattr(worker, "inspect_budget_initialization", AsyncMock(return_value=status))
    log = MagicMock()
    monkeypatch.setattr(worker, "logger", log)
    token = worker._authority.set(MagicMock())
    try:
        result = await worker.handle_funder_hourly_reconciliation("qa-tenant", {})
    finally:
        worker._authority.reset(token)
    outcome = "unavailable" if phase == "enrollment" and failure else "existing"
    assert result["enrollment"] == outcome
    assert result["generation_retirement"] == ("unavailable" if phase == "retirement" else "idle")
    assert result["rollover"] == {"rolled_over": 0}
    assert result["reconciliation"] == {"checked": 1}
    assert result["initialization"]["ready"] is False
    assert result["initialization"]["reason"] == "live_unavailable"
    log.info.assert_called_once()
    if phase == "retirement":
        record = log.error if type(failure) is RuntimeError else log.warning
        record.assert_called_once()
        assert record.call_args.kwargs["event"] == (
            "budget_generation_retirement_failed"
            if type(failure) is RuntimeError
            else "budget_generation_retirement_unavailable"
        )
        assert record.call_args.kwargs["data"]["tenant"] == "qa-tenant"
        assert "secret123" not in str(record.call_args)
    if type(failure) is RuntimeError:
        log.error.assert_called_once()
        assert "secret123" not in str(log.error.call_args)
    else:
        log.error.assert_not_called()
    rollover.assert_awaited_once()
    reconcile.assert_awaited_once()
    metric.assert_called_once_with("budget.enrollment", tags=["tenant:qa-tenant", f"outcome:{outcome}"])


@pytest.mark.parametrize("phase", ["retirement", "enrollment"])
async def test_worker_cancellation_propagates_without_starting_more_recovery(monkeypatch, phase):
    retirement = AsyncMock(return_value="idle")
    enrollment = AsyncMock(return_value="existing")
    (retirement if phase == "retirement" else enrollment).side_effect = asyncio.CancelledError
    monkeypatch.setattr(worker, "retire_due_funder_generations", retirement)
    monkeypatch.setattr(worker, "reconcile_user_counters", AsyncMock(return_value=True))
    monkeypatch.setattr(worker, "reconcile_run_counters", AsyncMock(return_value=True))
    monkeypatch.setattr(worker, "reconcile_missing_tenant_budget", enrollment)
    rollover = AsyncMock(side_effect=AssertionError("Cancelled recovery advanced to rollover"))
    monkeypatch.setattr(worker, "roll_over_due_funders", rollover)
    token = worker._authority.set(MagicMock())
    try:
        with pytest.raises(asyncio.CancelledError):
            await worker.handle_funder_hourly_reconciliation("qa-tenant", {})
    finally:
        worker._authority.reset(token)
    rollover.assert_not_awaited()
    if phase == "retirement":
        enrollment.assert_not_awaited()
