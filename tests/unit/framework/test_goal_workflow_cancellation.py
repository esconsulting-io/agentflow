from __future__ import annotations

from typing import Any

import pytest

from framework.extensions.workflow_events import (
    WorkflowEventWaitCancellation,
    WorkflowEventWaitHandle,
    WorkflowEventWaitRequest,
    workflow_event_provider_registry,
)
from framework.services import goal_workflow_cancellation

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _WorkflowEventProvider:
    def __init__(self) -> None:
        self.cancellation_requests: list[WorkflowEventWaitCancellation] = []

    async def fetch_event_catalog(self, *, tool_name: str) -> dict[str, object]:
        return {"tool_name": tool_name}

    async def start_external_wait(self, request: WorkflowEventWaitRequest) -> WorkflowEventWaitHandle:
        raise NotImplementedError("cancellation tests do not start external waits")

    async def cancel_external_wait(self, request: WorkflowEventWaitCancellation) -> None:
        self.cancellation_requests.append(request)


@pytest.fixture(autouse=True)
def workflow_event_provider() -> _WorkflowEventProvider:
    snapshot = workflow_event_provider_registry.snapshot()
    provider = _WorkflowEventProvider()
    workflow_event_provider_registry.restore(provider)
    try:
        yield provider
    finally:
        workflow_event_provider_registry.restore(snapshot)


async def test_cancel_goal_external_wait_builds_provider_request(
    workflow_event_provider: _WorkflowEventProvider,
) -> None:
    await goal_workflow_cancellation.cancel_goal_external_wait(
        workflow_run_id="inst_1",
        reason="AgentFlow goal continuation failed.",
    )

    assert workflow_event_provider.cancellation_requests == [
        WorkflowEventWaitCancellation(
            workflow_run_id="inst_1",
            reason="AgentFlow goal continuation failed.",
        )
    ]


async def test_cancel_goal_external_wait_best_effort_swallows_operational_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _cancel_goal_external_wait(**_kwargs: str) -> dict[str, Any]:
        raise RuntimeError("api down")

    monkeypatch.setattr(goal_workflow_cancellation, "cancel_goal_external_wait", _cancel_goal_external_wait)

    await goal_workflow_cancellation.cancel_goal_external_wait_best_effort(
        workflow_run_id="inst_1",
        reason="AgentFlow goal continuation failed.",
    )
