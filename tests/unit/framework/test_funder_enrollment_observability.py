"""Enrollment outcome is observable without changing independent recovery work."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from framework.budget.funder_authority import AuthorityUnavailable
from framework.workers import funder_recovery_worker as worker


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", [False, True])
async def test_enrollment_outcome_is_separate_from_completed_handler(monkeypatch, unavailable):
    enrollment = AsyncMock(return_value="existing")
    if unavailable:
        enrollment.side_effect = AuthorityUnavailable("pending accounting")
    rollover = AsyncMock(return_value={"rolled_over": 0})
    reconcile = AsyncMock(return_value={"checked": 1})
    metric = MagicMock()
    monkeypatch.setattr(worker, "reconcile_missing_tenant_budget", enrollment)
    monkeypatch.setattr(worker, "roll_over_due_funders", rollover)
    monkeypatch.setattr(worker, "reconcile_due_funders", reconcile)
    monkeypatch.setattr(worker, "safe_increment", metric)
    token = worker._authority.set(MagicMock())
    try:
        result = await worker._reconcile("qa-tenant", {})
    finally:
        worker._authority.reset(token)
    outcome = "unavailable" if unavailable else "existing"
    assert result["enrollment"] == outcome
    rollover.assert_awaited_once()
    reconcile.assert_awaited_once()
    metric.assert_called_once_with("budget.enrollment", tags=["tenant:qa-tenant", f"outcome:{outcome}"])
