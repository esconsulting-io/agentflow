"""Tests for fire_and_forget + drain_background_tasks."""

import asyncio

import pytest

from framework.utils.async_tasks import (
    _background_tasks,
    drain_background_tasks,
    fire_and_forget,
)


@pytest.fixture(autouse=True)
def _clear_registry():
    """Each test starts with an empty background-task registry."""
    _background_tasks.clear()
    yield
    for t in list(_background_tasks):
        if not t.done():
            t.cancel()
    _background_tasks.clear()


class TestDrainHappyPath:
    @pytest.mark.asyncio
    async def test_drains_completed_tasks(self):
        results: list[str] = []

        async def fast(label: str) -> None:
            await asyncio.sleep(0)
            results.append(label)

        fire_and_forget(fast("a"), description="a")
        fire_and_forget(fast("b"), description="b")

        await drain_background_tasks(timeout=1.0)

        assert sorted(results) == ["a", "b"]
        assert _background_tasks == set()

    @pytest.mark.asyncio
    async def test_no_pending_tasks_returns_immediately(self):
        await drain_background_tasks(timeout=0.01)


class TestDrainTimeoutDoesNotCancelInFlightWork:
    """At the timeout boundary, completed tasks keep their results and
    only genuinely-still-running tasks are cancelled.
    """

    @pytest.mark.asyncio
    async def test_completed_tasks_keep_results_when_others_hang(self):
        completed: list[str] = []

        async def quick() -> None:
            await asyncio.sleep(0.01)
            completed.append("quick")

        async def slow() -> None:
            try:
                await asyncio.sleep(10.0)
                completed.append("slow")
            except asyncio.CancelledError:
                completed.append("slow-cancelled")
                raise

        quick_task = fire_and_forget(quick(), description="quick")
        slow_task = fire_and_forget(slow(), description="slow")

        await drain_background_tasks(timeout=0.2)

        assert "quick" in completed, "Quick task should have completed before timeout"
        assert "slow-cancelled" in completed, "Slow task should be cancelled at timeout"
        assert quick_task.done() and not quick_task.cancelled()
        assert slow_task.done() and slow_task.cancelled()

    @pytest.mark.asyncio
    async def test_hung_task_is_cancelled_and_awaited(self):
        cancellation_seen = asyncio.Event()

        async def hangs() -> None:
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                cancellation_seen.set()
                raise

        task = fire_and_forget(hangs(), description="hangs")

        await drain_background_tasks(timeout=0.05)

        assert task.done()
        assert task.cancelled()
        assert cancellation_seen.is_set(), "Cancellation must reach the task body"
