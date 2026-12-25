"""Tests for fire_and_forget + drain_background_tasks."""

import asyncio

from agentflow_core.utils.async_tasks import (
    _background_tasks,
    drain_background_tasks,
    fire_and_forget,
)

# Background tasks are tracked per event loop, so each async test starts with an empty registry.


class TestDrainHappyPath:
    async def test_drains_completed_tasks(self):
        results: list[str] = []

        async def fast(label: str) -> None:
            await asyncio.sleep(0)
            results.append(label)

        fire_and_forget(fast("a"), description="a")
        fire_and_forget(fast("b"), description="b")

        await drain_background_tasks(timeout=1.0)

        assert sorted(results) == ["a", "b"]
        assert _background_tasks.get() == set()

    async def test_no_pending_tasks_returns_immediately(self):
        await drain_background_tasks(timeout=0.01)

    async def test_waits_for_a_task_scheduled_by_a_draining_task(self):
        """A row applied during the drain must not lose its post-commit action.

        The inline outbox apply is exactly this shape: the applying task runs
        the handler, then fire-and-forgets whatever the handler returned as a
        post-commit action. Draining from a single snapshot returned before
        that second task existed, so shutdown dropped the stream wake for any
        row that happened to be applying at the time.
        """
        landed: list[str] = []

        async def post_commit() -> None:
            # A real post-commit action does I/O, so it cannot finish in the
            # same event-loop tick that ``asyncio.wait`` uses to notice its
            # parent finished. Without that, the drain looks correct by luck.
            await asyncio.sleep(0.05)
            landed.append("post_commit")

        async def apply() -> None:
            await asyncio.sleep(0)
            fire_and_forget(post_commit(), description="post_commit")
            landed.append("apply")

        fire_and_forget(apply(), description="apply")

        await drain_background_tasks(timeout=2.0)

        assert landed == ["apply", "post_commit"]
        assert _background_tasks.get() == set()


class TestDrainTimeoutDoesNotCancelInFlightWork:
    """At the timeout boundary, completed tasks keep their results and
    only genuinely-still-running tasks are cancelled.
    """

    async def test_completed_tasks_keep_results_when_others_hang(self):
        completed: list[str] = []

        async def quick() -> None:
            await asyncio.sleep(0.01)
            completed.append("quick")

        async def slow() -> None:
            try:
                await asyncio.Event().wait()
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

    async def test_hung_task_is_cancelled_and_awaited(self):
        cancellation_seen = asyncio.Event()

        async def hangs() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancellation_seen.set()
                raise

        task = fire_and_forget(hangs(), description="hangs")

        await drain_background_tasks(timeout=0.05)

        assert task.done()
        assert task.cancelled()
        assert cancellation_seen.is_set(), "Cancellation must reach the task body"

    async def test_work_scheduled_by_a_cancelled_task_is_stopped_too(self):
        successors: list[asyncio.Task[bool]] = []

        async def hangs_then_schedules() -> None:
            try:
                await asyncio.Event().wait()
            finally:
                successors.append(fire_and_forget(asyncio.Event().wait(), description="successor"))

        fire_and_forget(hangs_then_schedules(), description="hangs")

        await drain_background_tasks(timeout=0.01)

        assert [task.cancelled() for task in successors] == [True]
