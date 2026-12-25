"""Interrupted external goal setup compensates the known wait and closes its local intent."""

import asyncio
from contextlib import suppress

import pytest

from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.errors import GoalServiceError
from agentflow_core.goals.models import GoalContinuationCreate
from agentflow_core.plugins.workflow_events import WorkflowEventWaitHandle, workflow_event_provider_registry
from agentflow_core.workers import goal_workflow_primitives
from tests.integration.test_atomic_goal_timer_wait import timer_goal  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("cleanup", ["second_cancellation", "provider_timeout", "local_close_timeout"])
async def test_cancelled_external_wait_setup_closes_intent_and_bounds_known_provider_cleanup(
    timer_goal,  # noqa: F811
    monkeypatch,
    cleanup,
):
    _database, owner, initial = timer_goal
    link_started, cancel_started, release_cancel, cancel_exited, close_started = (asyncio.Event() for _ in range(5))

    class LocalWorkflowProvider:
        def __init__(self):
            self.requests, self.cancellations, self.active_runs = [], [], set()

        async def fetch_event_catalog(self, *, tool_name):
            return {"source": "local-test-sink"}

        async def start_external_wait(self, request):
            self.requests.append(request)
            run_id = f"local_{request.continuation_id}"
            self.active_runs.add(run_id)
            return WorkflowEventWaitHandle(workflow_id="local-workflow", workflow_run_id=run_id)

        async def cancel_external_wait(self, request):
            self.cancellations.append(request)
            cancel_started.set()
            try:
                await release_cancel.wait()
                self.active_runs.remove(request.workflow_run_id)
            finally:
                cancel_exited.set()

    provider = LocalWorkflowProvider()
    previous_provider = workflow_event_provider_registry.snapshot()
    workflow_event_provider_registry.restore(provider)

    async def blocked_link(*_args, **_kwargs):
        link_started.set()
        await asyncio.Future()

    monkeypatch.setattr(GoalService, "record_continuation_workflow_link", blocked_link)
    if cleanup in {"provider_timeout", "local_close_timeout"}:
        monkeypatch.setattr(goal_workflow_primitives, "FAILED_SETUP_CLEANUP_TIMEOUT_SECONDS", 0.2, raising=False)
    if cleanup == "local_close_timeout":

        async def blocked_close(*_args, **_kwargs):
            close_started.set()
            await asyncio.Future()

        monkeypatch.setattr(GoalService, "close_continuation", blocked_close)
    config = {"waitType": "event", "source": "local-test-sink", "eventType": "updated", "eventFilter": {}}
    payload = GoalContinuationCreate(
        goal_id=initial.goal.id,
        summary="Wait for the local test update",
        actor_type="system",
        actor_id="external_wait_test",
        idempotency_key="cancelled-external-wait",
        expected_event=config,
    )
    task = asyncio.create_task(
        goal_workflow_primitives.request_goal_workflow_primitive(
            payload,
            primitive="wait_until",
            config=config,
            user_id=owner,
        )
    )
    try:
        await asyncio.wait_for(link_started.wait(), timeout=1)
        task.cancel()
        try:
            expected_cleanup = close_started if cleanup == "local_close_timeout" else cancel_started
            await asyncio.wait_for(expected_cleanup.wait(), timeout=1)
        except TimeoutError:
            [continuation] = await GoalService.list_continuations(initial.goal.id)
            raise AssertionError(
                f"cancelled setup left {continuation.status} intent without provider cleanup"
            ) from None
        if cleanup == "second_cancellation":
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            release_cancel.set()
        done, _ = await asyncio.wait({task}, timeout=1)
        assert done, "cleanup must not begin another unbounded I/O after its deadline"
        with pytest.raises(asyncio.CancelledError):
            await task
        if cleanup == "local_close_timeout":
            assert not cancel_started.is_set()
        else:
            assert cancel_exited.is_set()  # No detached cleanup task survives the caller.
        [continuation] = await GoalService.list_continuations(initial.goal.id)
        assert continuation.status == ("active" if cleanup == "local_close_timeout" else "failed")
        assert len(provider.requests) == 1
        assert len(provider.cancellations) == (0 if cleanup == "local_close_timeout" else 1)
        if provider.cancellations:
            assert provider.cancellations[0].workflow_run_id == f"local_{continuation.id}"
        assert provider.active_runs == (set() if cleanup == "second_cancellation" else {f"local_{continuation.id}"})
        assert (await GoalService.get_goal(initial.goal.id)).goal.status == initial.goal.status
        if cleanup != "local_close_timeout":
            # A failed setup is not permission to create another external wait under the same identity.
            with pytest.raises(GoalServiceError, match="already exists but is failed"):
                await goal_workflow_primitives.request_goal_workflow_primitive(
                    payload,
                    primitive="wait_until",
                    config=config,
                    user_id=owner,
                )
            assert len(provider.requests) == 1
    finally:
        release_cancel.set()
        if not task.done():
            task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        workflow_event_provider_registry.restore(previous_provider)


async def test_cancelling_after_wait_checkpoint_commit_preserves_the_accepted_wait(timer_goal, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    _database, owner, initial = timer_goal
    provider = SimpleNamespace(
        fetch_event_catalog=AsyncMock(return_value={}),
        start_external_wait=AsyncMock(return_value=WorkflowEventWaitHandle("local-workflow", "committed-wait")),
        cancel_external_wait=AsyncMock(),
    )
    previous_provider = workflow_event_provider_registry.snapshot()
    workflow_event_provider_registry.restore(provider)
    committed = asyncio.Event()
    real_checkpoint = GoalService.record_checkpoint

    async def pause_after_commit(*args, **kwargs):
        result = await real_checkpoint(*args, **kwargs)
        committed.set()
        await asyncio.Future()
        return result

    monkeypatch.setattr(GoalService, "record_checkpoint", pause_after_commit)
    config = {"waitType": "event", "source": "local-test-sink", "eventType": "updated", "eventFilter": {}}
    payload = GoalContinuationCreate(
        goal_id=initial.goal.id,
        summary="Accepted event wait",
        actor_type="system",
        actor_id="external_wait_test",
        idempotency_key="committed-external-wait",
        expected_event=config,
    )
    task = asyncio.create_task(
        goal_workflow_primitives.request_goal_workflow_primitive(
            payload,
            primitive="wait_until",
            config=config,
            user_id=owner,
        )
    )
    try:
        await asyncio.wait_for(committed.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        [continuation] = await GoalService.list_continuations(initial.goal.id)
        assert continuation.status == "active"
        assert continuation.workflow_run_id == "committed-wait"
        assert (await GoalService.get_goal(initial.goal.id)).goal.status == "waiting"
        provider.cancel_external_wait.assert_not_awaited()
        monkeypatch.setattr(GoalService, "record_checkpoint", real_checkpoint)
        repeated = await goal_workflow_primitives.request_goal_workflow_primitive(
            payload,
            primitive="wait_until",
            config=config,
            user_id=owner,
        )
        assert repeated.continuation.id == continuation.id
        assert repeated.snapshot.goal.status == "waiting"
        provider.start_external_wait.assert_awaited_once()
    finally:
        if not task.done():
            task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        workflow_event_provider_registry.restore(previous_provider)
