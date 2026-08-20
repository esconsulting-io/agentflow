"""Deploy-time attribution must not cut over while the old release still writes."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from framework.budget import activation as activation_module
from framework.budget.activation import (
    BudgetBackfillResult,
    drive_legacy_budget_backfill,
)


def _session_factory(session):
    @asynccontextmanager
    async def factory():
        yield session

    return factory


class _Session:
    def begin(self):
        @asynccontextmanager
        async def _transaction():
            yield None

        return _transaction()


@pytest.mark.asyncio
async def test_driver_runs_until_the_backlog_is_exhausted(monkeypatch) -> None:
    results = [
        BudgetBackfillResult(state="backfilling", rows_backfilled=500),
        BudgetBackfillResult(state="backfilling", rows_backfilled=500),
        BudgetBackfillResult(state="backfilling", rows_backfilled=0, exhausted=True),
    ]

    async def fake_batch(session, *, batch_size):  # noqa: ANN001
        return results.pop(0)

    monkeypatch.setattr(activation_module, "backfill_legacy_budget_usage_in_session", fake_batch)

    progress = await drive_legacy_budget_backfill(_session_factory(_Session()))

    assert progress.outcome == "exhausted"
    assert progress.rows_backfilled == 1000
    assert not results


@pytest.mark.asyncio
async def test_driver_yields_when_another_worker_holds_the_lease(monkeypatch) -> None:
    async def fake_batch(session, *, batch_size):  # noqa: ANN001
        return BudgetBackfillResult(state="leased")

    monkeypatch.setattr(activation_module, "backfill_legacy_budget_usage_in_session", fake_batch)

    progress = await drive_legacy_budget_backfill(_session_factory(_Session()))

    assert progress.outcome == "leased"
    assert progress.rows_backfilled == 0


@pytest.mark.asyncio
async def test_driver_returns_at_the_deadline_rather_than_blocking_a_release(monkeypatch) -> None:
    """A release must never be blocked forever by an oversized backlog."""

    calls = {"count": 0}
    clock = {"now": 0.0}

    async def fake_batch(session, *, batch_size):  # noqa: ANN001
        calls["count"] += 1
        clock["now"] += 5.0
        return BudgetBackfillResult(state="backfilling", rows_backfilled=500)

    monkeypatch.setattr(activation_module, "backfill_legacy_budget_usage_in_session", fake_batch)
    monkeypatch.setattr(activation_module.time, "monotonic", lambda: clock["now"])

    progress = await drive_legacy_budget_backfill(
        _session_factory(_Session()),
        deadline_seconds=12.0,
    )

    assert progress.outcome == "deadline"
    assert calls["count"] == 3
    assert progress.rows_backfilled == 1500


@pytest.mark.asyncio
async def test_driver_rejects_a_non_positive_deadline() -> None:
    with pytest.raises(ValueError, match="deadline_seconds"):
        await drive_legacy_budget_backfill(_session_factory(_Session()), deadline_seconds=0)
