from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agentflow_core.agents import goal_wake
from agentflow_core.agents.goal_continuation_runner import _winning_wait_config
from agentflow_core.agents.goal_wake import wake_goal
from agentflow_core.goals.errors import GoalServiceError
from agentflow_core.goals.models import GoalContinuationRequest, GoalRunData, GoalSnapshot
from agentflow_core.goals.service_support import GoalContinuationRequestRecord
from agentflow_core.goals.wake_types import WakeReason, continuation_wake_event_type


def _snapshot(*, status: str = "waiting") -> GoalSnapshot:
    now = datetime(2026, 7, 30, 12, 0, 0)
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Wait for the customer response",
            status=status,
            version=4,
            created_by_user_id="auth0|owner",
            created_at=now,
            updated_at=now,
        )
    )


def _record(request: GoalContinuationRequest) -> GoalContinuationRequestRecord:
    return GoalContinuationRequestRecord(
        snapshot=_snapshot(),
        continuation_id="gcont_1",
        idempotency_key=request.idempotency_key,
        event_type="continuation_requested",
        actor_type=request.actor_type,
        summary=request.summary,
        source_event_id=request.source_event_id,
        actor_id=request.actor_id,
        metadata=request.metadata,
        continuation_status="completed",
    )


@pytest.mark.parametrize(
    ("reason", "continuation_id"),
    [
        (WakeReason.TIMER_FIRED, None),
        (WakeReason.EVENT_FIRED, None),
        (WakeReason.WAIT_STALE, None),
        (WakeReason.SYSTEM_RECHECK, None),
        (WakeReason.DEADLINE_OVERDUE, "gcont_1"),
        (WakeReason.ORPHANED_WAIT, "gcont_1"),
        (WakeReason.USER_CHECK_NOW, "gcont_1"),
    ],
)
async def test_wake_goal_rejects_reason_transport_mismatches(
    reason: WakeReason,
    continuation_id: str | None,
) -> None:
    with pytest.raises(GoalServiceError, match="continuation_id"):
        await wake_goal(
            "goal_1",
            reason=reason,
            payload={"signal": "unchanged"},
            continuation_id=continuation_id,
        )


async def test_continuation_wake_preserves_reason_payload_and_winner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {"branch_id": "check_in", "purpose": "Reassess the customer reply"}
    record_request = Mock()

    async def _record_request(
        continuation_id: str,
        request: GoalContinuationRequest,
        *,
        feature_enabled: bool,
        goal_id: str,
        winning_timer_job_id: str | None,
        wake_reason: WakeReason,
    ) -> GoalContinuationRequestRecord:
        record_request(
            continuation_id,
            request,
            feature_enabled=feature_enabled,
            goal_id=goal_id,
            winning_timer_job_id=winning_timer_job_id,
            wake_reason=wake_reason,
        )
        return _record(request)

    monkeypatch.setattr(
        goal_wake.GoalService,
        "record_continuation_request_and_enqueue_follow_up",
        _record_request,
    )
    monkeypatch.setattr(goal_wake, "get_current_tenant", lambda: "tenant_1")
    monkeypatch.setattr(goal_wake, "is_goal_feature_enabled", lambda _tenant_id: True)

    result = await wake_goal(
        "goal_1",
        reason=WakeReason.TIMER_FIRED,
        payload=payload,
        continuation_id="gcont_1",
        branch_id="check_in",
    )

    assert result.record is not None
    continuation_id, request = record_request.call_args.args
    assert continuation_id == "gcont_1"
    assert request.actor_type == "system"
    assert request.metadata["wake"] == {
        "reason": "timer_fired",
        "payload": payload,
    }
    assert record_request.call_args.kwargs == {
        "feature_enabled": True,
        "goal_id": "goal_1",
        "winning_timer_job_id": goal_wake.goal_timer_job_id("gcont_1", "check_in"),
        "wake_reason": WakeReason.TIMER_FIRED,
    }


async def test_system_recheck_excludes_its_running_timer_job_from_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _record_request(
        continuation_id: str,
        request: GoalContinuationRequest,
        **kwargs: Any,
    ) -> GoalContinuationRequestRecord:
        captured.update({"continuation_id": continuation_id, "request": request, "kwargs": kwargs})
        return _record(request)

    monkeypatch.setattr(
        goal_wake.GoalService,
        "record_continuation_request_and_enqueue_follow_up",
        _record_request,
    )
    monkeypatch.setattr(goal_wake, "get_current_tenant", lambda: "tenant_1")
    monkeypatch.setattr(goal_wake, "is_goal_feature_enabled", lambda _tenant_id: True)

    await wake_goal(
        "goal_1",
        reason=WakeReason.SYSTEM_RECHECK,
        payload={"purpose": "System re-check", "root_call_id": "root_1"},
        continuation_id="gcont_1",
    )

    job_id = goal_wake.goal_timer_job_id("gcont_1", "system_recheck")
    assert captured["request"].actor_id == job_id
    assert captured["kwargs"]["winning_timer_job_id"] == job_id


async def test_continuationless_wake_enqueues_reason_and_payload_verbatim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {"deadline_at": "2026-07-30T12:00:00"}
    snapshot = _snapshot(status="in_progress")
    enqueue = AsyncMock(return_value="job_1")
    monkeypatch.setattr(goal_wake.GoalService, "get_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(goal_wake, "enqueue_goal_progress_follow_up", enqueue)

    result = await wake_goal(
        "goal_1",
        reason=WakeReason.DEADLINE_OVERDUE,
        payload=payload,
    )

    assert result.snapshot is snapshot
    assert result.job_id == "job_1"
    enqueue.assert_awaited_once()
    assert enqueue.await_args.kwargs["snapshot"] is snapshot
    assert enqueue.await_args.kwargs["run_user_id"] == "auth0|owner"
    assert enqueue.await_args.kwargs["wake_reason"] == WakeReason.DEADLINE_OVERDUE
    assert enqueue.await_args.kwargs["wake_payload"] is payload


async def test_event_wake_preserves_callback_body_and_maps_single_external_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback_body = {
        "actor_id": "run_1",
        "summary": "Customer replied",
        "source_event_id": "event_1",
        "idempotency_key": "event_1",
        "metadata": {
            "workflow": {"journeyUuid": "journey_1", "instanceUuid": "run_1"},
            "wakeResult": {"primitive": "wait_until", "outcome": "matched", "waitType": "event"},
            "waitSignature": {
                "config": {
                    "branches": [
                        {
                            "id": "reply",
                            "waitType": "event",
                            "source": "mail",
                            "eventType": "email_received",
                        },
                        {
                            "id": "check_in",
                            "waitType": "timer",
                            "durationValue": 3600,
                            "durationUnit": "seconds",
                        },
                    ]
                }
            },
        },
    }
    captured: dict[str, Any] = {}

    async def _record(
        continuation_id: str,
        request: GoalContinuationRequest,
        **kwargs: Any,
    ) -> GoalContinuationRequestRecord:
        captured.update({"continuation_id": continuation_id, "request": request, "kwargs": kwargs})
        return GoalContinuationRequestRecord(
            snapshot=_snapshot(),
            continuation_id="gcont_1",
            idempotency_key=request.idempotency_key,
            event_type="continuation_requested",
            actor_type=request.actor_type,
            actor_id="run_1",
            metadata=request.metadata,
            continuation_status="completed",
        )

    monkeypatch.setattr(
        goal_wake.GoalService,
        "record_continuation_request_and_enqueue_follow_up",
        _record,
    )
    monkeypatch.setattr(goal_wake, "get_current_tenant", lambda: "tenant_1")
    monkeypatch.setattr(goal_wake, "is_goal_feature_enabled", lambda _tenant_id: True)

    await wake_goal(
        "goal_1",
        reason=WakeReason.EVENT_FIRED,
        payload=callback_body,
        continuation_id="gcont_1",
    )

    request = captured["request"]
    assert request.metadata["wakeResult"].get("branchId") is None
    assert _winning_wait_config(request.metadata)["id"] == "reply"
    assert request.metadata["wake"] == {
        "reason": "event_fired",
        "payload": callback_body,
    }
    assert callback_body["metadata"]["wakeResult"].get("branchId") is None


def test_matching_checks_workflow_identity_only_for_event_wakes(
    goal_and_continuation: tuple[Any, Any],
) -> None:
    goal, continuation = goal_and_continuation
    mismatched_workflow = GoalContinuationRequest(
        actor_type="workflow",
        actor_id="different_run",
        idempotency_key="event_1",
        metadata={"workflow": {"journeyUuid": "different_journey"}},
    )
    internal = GoalContinuationRequest(
        actor_type="system",
        actor_id="goal_timer_job_1",
        idempotency_key="timer_1",
        metadata={"wake": {"reason": "timer_fired", "payload": {}}},
    )

    assert continuation_wake_event_type(
        goal=goal,
        continuation=continuation,
        payload=mismatched_workflow,
        reason=WakeReason.EVENT_FIRED,
        feature_enabled=True,
    ) == ("continuation_ignored", "workflow_mismatch")
    assert continuation_wake_event_type(
        goal=goal,
        continuation=continuation,
        payload=internal,
        reason=WakeReason.TIMER_FIRED,
        feature_enabled=True,
    ) == ("continuation_requested", None)


@pytest.fixture
def goal_and_continuation() -> tuple[Any, Any]:
    from agentflow_core.goals.models import GoalContinuationData

    now = datetime(2026, 7, 30, 12, 0, 0)
    goal = _snapshot().goal
    continuation = GoalContinuationData(
        id="gcont_1",
        goal_id=goal.id,
        conversation_id=goal.conversation_id,
        goal_version=goal.version,
        status="active",
        summary="Wait",
        workflow_id="journey_1",
        workflow_run_id="run_1",
        created_at=now,
        updated_at=now,
    )
    return goal, continuation
