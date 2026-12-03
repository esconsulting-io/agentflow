"""Enrollment outcome is observable without changing independent recovery work."""

import asyncio
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from framework.budget.funder_authority import AuthorityUnavailable
from framework.budget.initialization_status import BudgetInitializationStatus
from framework.budget.policy_initialization import BudgetPolicyInitializationConflict
from framework.budget.providers import tenant_budget_context
from framework.workers import funder_recovery_worker as worker


@pytest.mark.parametrize(
    "failure",
    [
        None,
        AuthorityUnavailable("pending accounting"),
        BudgetPolicyInitializationConflict("retained version without pointer"),
        RuntimeError("password=secret123"),
    ],
)
async def test_enrollment_outcome_is_separate_from_completed_handler(monkeypatch, failure):
    enrollment = AsyncMock(return_value="existing")
    if failure:
        enrollment.side_effect = failure
    rollover = AsyncMock(return_value={"rolled_over": 0})
    reconcile = AsyncMock(return_value={"checked": 1})
    metric = MagicMock()
    monkeypatch.setattr(worker, "reconcile_missing_tenant_budget", enrollment)
    monkeypatch.setattr(worker, "roll_over_due_funders", rollover)
    monkeypatch.setattr(worker, "reconcile_due_funders", reconcile)
    monkeypatch.setattr(worker, "retire_due_funder_generations", AsyncMock(return_value="idle"))
    monkeypatch.setattr(worker, "retire_closed_funder_receipts", AsyncMock(return_value="idle"))
    monkeypatch.setattr(worker, "reconcile_requested_funders", AsyncMock(return_value={}))
    monkeypatch.setattr(worker, "safe_increment", metric)
    monkeypatch.setattr(worker, "_reconcile_user_counters", AsyncMock(return_value=True))
    monkeypatch.setattr(worker, "_reconcile_run_counters", AsyncMock(return_value=True))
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
    outcome = "unavailable" if failure else "existing"
    assert result["enrollment"] == outcome
    assert result["initialization"]["ready"] is False
    assert result["initialization"]["reason"] == "live_unavailable"
    log.info.assert_called_once()
    if type(failure) is RuntimeError:
        log.error.assert_called_once()
        assert "secret123" not in str(log.error.call_args)
    else:
        log.error.assert_not_called()
    rollover.assert_awaited_once()
    reconcile.assert_awaited_once()
    metric.assert_called_once_with("budget.enrollment", tags=["tenant:qa-tenant", f"outcome:{outcome}"])


async def test_worker_cancellation_propagates_without_starting_more_recovery(monkeypatch):
    monkeypatch.setattr(worker, "retire_due_funder_generations", AsyncMock(return_value="idle"))
    monkeypatch.setattr(worker, "_reconcile_user_counters", AsyncMock(return_value=True))
    monkeypatch.setattr(worker, "_reconcile_run_counters", AsyncMock(return_value=True))
    monkeypatch.setattr(worker, "reconcile_missing_tenant_budget", AsyncMock(side_effect=asyncio.CancelledError))
    rollover = AsyncMock()
    monkeypatch.setattr(worker, "roll_over_due_funders", rollover)
    token = worker._authority.set(MagicMock())
    try:
        with pytest.raises(asyncio.CancelledError):
            await worker.handle_funder_hourly_reconciliation("qa-tenant", {})
    finally:
        worker._authority.reset(token)
    rollover.assert_not_awaited()
