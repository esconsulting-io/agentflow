from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.context.tool_context import set_conversation_id
from framework.evals.context import fixture_scope
from framework.evals.graphql_bridge import maybe_serve_fixture_graphql
from framework.exceptions import ToolError
from framework.extensions.workflow_events import (
    WorkflowEventWaitCancellation,
    WorkflowEventWaitHandle,
    WorkflowEventWaitRequest,
    workflow_event_provider_registry,
)
from framework.services import goal_workflow_cancellation
from framework.utils import graphql_helper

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
        await maybe_serve_fixture_graphql(
            "CancelJourneyInstance",
            {"id": request.workflow_run_id, "reason": request.reason},
            tool_name="goal_runtime_primitive",
        )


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


async def test_eval_cancel_uses_boundary_fixture_without_graphql(monkeypatch: pytest.MonkeyPatch) -> None:
    get_graphql_client = AsyncMock(
        side_effect=AssertionError("eval cancellation must not acquire a live GraphQL client")
    )
    monkeypatch.setattr(graphql_helper, "get_graphql_client", get_graphql_client)

    set_conversation_id("conv_1")
    try:
        with fixture_scope("core"):
            compiled = await maybe_serve_fixture_graphql(
                "RequestAgentflowGoalWorkflowPrimitive",
                {"input": {"continuationId": "gcont_cancel_1"}},
                tool_name="goal_runtime_primitive",
            )
            assert compiled is not None
            instance_id = compiled["requestAgentflowGoalWorkflowPrimitive"]["instanceUuid"]
            await goal_workflow_cancellation.cancel_goal_external_wait(
                workflow_run_id=instance_id,
                reason="AgentFlow goal continuation completed.",
            )
    finally:
        set_conversation_id(None)

    get_graphql_client.assert_not_awaited()


async def test_eval_cancel_rejects_unknown_or_journey_workflow_id() -> None:
    set_conversation_id("conv_2")
    try:
        with fixture_scope("core"):
            compiled = await maybe_serve_fixture_graphql(
                "RequestAgentflowGoalWorkflowPrimitive",
                {"input": {"continuationId": "gcont_cancel_2"}},
                tool_name="goal_runtime_primitive",
            )
            assert compiled is not None
            journey_id = compiled["requestAgentflowGoalWorkflowPrimitive"]["journeyUuid"]
            for workflow_run_id in (journey_id, "unknown-instance"):
                with pytest.raises(ToolError) as exc_info:
                    await goal_workflow_cancellation.cancel_goal_external_wait(
                        workflow_run_id=workflow_run_id,
                        reason="AgentFlow goal continuation completed.",
                    )
                assert exc_info.value.error_type == "EVAL_FIXTURE_CONTEXT_INVALID"
    finally:
        set_conversation_id(None)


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
