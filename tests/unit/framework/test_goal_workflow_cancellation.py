from __future__ import annotations

from typing import Any

import pytest

from framework.services import goal_workflow_cancellation

pytestmark = [pytest.mark.unit, pytest.mark.fast]


async def test_cancel_goal_workflow_instance_uses_internal_graphql(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def _execute_graphql(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return {"cancelJourneyInstance": {"uuid": "inst_1", "state": "CANCELED"}}

    monkeypatch.setattr(goal_workflow_cancellation, "execute_graphql", _execute_graphql)

    result = await goal_workflow_cancellation.cancel_goal_workflow_instance(
        workflow_run_id="inst_1",
        reason="AgentFlow goal continuation failed.",
    )

    assert result == {"uuid": "inst_1", "state": "CANCELED"}
    assert captured["args"] == (
        "CancelJourneyInstance",
        goal_workflow_cancellation.CANCEL_JOURNEY_INSTANCE_MUTATION,
        {"id": "inst_1", "reason": "AgentFlow goal continuation failed."},
    )
    assert captured["kwargs"] == {
        "tool_name": "goal_runtime_primitive",
        "prefer_internal_auth": True,
    }


async def test_cancel_goal_workflow_instance_best_effort_swallows_operational_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _cancel_goal_workflow_instance(**_kwargs: str) -> dict[str, Any]:
        raise RuntimeError("api down")

    monkeypatch.setattr(goal_workflow_cancellation, "cancel_goal_workflow_instance", _cancel_goal_workflow_instance)

    await goal_workflow_cancellation.cancel_goal_workflow_instance_best_effort(
        workflow_run_id="inst_1",
        reason="AgentFlow goal continuation failed.",
    )
