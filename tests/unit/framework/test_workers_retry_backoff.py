"""Unit tests for ScheduledWakeWorker exponential retry-delay calculation.

The helper is a thin wrapper around ``tenacity.wait_exponential``; these tests
pin the resulting delay schedule so swaps in the underlying implementation
cannot silently change retry timing.
"""

from __future__ import annotations

import pytest

from framework.context.tool_context import get_tenant_id
from framework.database.connection import get_current_tenant
from framework.workers.scheduled_wake_worker import ScheduledWakeWorker

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _worker(*, base: int, mx: int, monkeypatch: pytest.MonkeyPatch) -> ScheduledWakeWorker:
    monkeypatch.setenv("SCHEDULED_WAKE_RETRY_BASE_SECONDS", str(base))
    monkeypatch.setenv("SCHEDULED_WAKE_RETRY_MAX_SECONDS", str(mx))
    return ScheduledWakeWorker(tenant="tenant_a")


def test_retry_delay_default_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default base=30s, max=300s — doubles each attempt and clamps at the cap."""
    worker = _worker(base=30, mx=300, monkeypatch=monkeypatch)

    assert worker._retry_delay_seconds(1) == 30
    assert worker._retry_delay_seconds(2) == 60
    assert worker._retry_delay_seconds(3) == 120
    assert worker._retry_delay_seconds(4) == 240
    # Cap reached.
    assert worker._retry_delay_seconds(5) == 300
    assert worker._retry_delay_seconds(6) == 300
    assert worker._retry_delay_seconds(20) == 300


def test_retry_delay_custom_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-default base/max still produces the same min(base * 2**(n-1), max) schedule."""
    worker = _worker(base=15, mx=200, monkeypatch=monkeypatch)

    assert worker._retry_delay_seconds(1) == 15
    assert worker._retry_delay_seconds(2) == 30
    assert worker._retry_delay_seconds(3) == 60
    assert worker._retry_delay_seconds(4) == 120
    # 15 * 2**4 = 240, clamps to 200.
    assert worker._retry_delay_seconds(5) == 200
    assert worker._retry_delay_seconds(99) == 200


def test_retry_delay_clamps_low_attempt_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    """attempts < 1 must not produce negative exponents or underflow."""
    worker = _worker(base=30, mx=300, monkeypatch=monkeypatch)

    # attempts is incremented to >= 1 when a row is claimed, but the helper
    # must still be defensive against 0/negative inputs.
    assert worker._retry_delay_seconds(0) == 30
    assert worker._retry_delay_seconds(-5) == 30


def test_retry_delay_when_base_equals_max(monkeypatch: pytest.MonkeyPatch) -> None:
    """When base == max, every attempt returns the constant cap."""
    worker = _worker(base=45, mx=45, monkeypatch=monkeypatch)

    assert worker._retry_delay_seconds(1) == 45
    assert worker._retry_delay_seconds(2) == 45
    assert worker._retry_delay_seconds(10) == 45


@pytest.mark.asyncio
async def test_setup_uses_normalized_tenant_for_database_and_tool_context() -> None:
    worker = ScheduledWakeWorker(tenant=" Tenant_A ")

    try:
        await worker.setup()

        assert worker.tenant == "tenant_a"
        assert get_current_tenant() == "tenant_a"
        assert get_tenant_id() == "tenant_a"
    finally:
        await worker.teardown()
