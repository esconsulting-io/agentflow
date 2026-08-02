from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

from pydantic import ValidationError
import pytest

from framework.context.tool_context import set_conversation_id
from framework.evals.context import fixture_scope
from framework.exceptions import ToolError
from framework.goals.models import GoalContinuationCreate, GoalContinuationData, GoalRunData, GoalSnapshot
from framework.services import goal_workflow_primitives
from framework.services.goal_service import GoalServiceError
from framework.services.goal_workflow_primitives import (
    request_goal_workflow_primitive,
    request_goal_workflow_primitive_via_api,
)
from framework.utils import graphql_helper

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 26, 12, 0, 0)


def _continuation(**overrides: Any) -> GoalContinuationData:
    data: dict[str, Any] = {
        "id": "gcont_1",
        "goal_id": "goal_1",
        "conversation_id": "conv_1",
        "goal_version": 3,
        "status": "active",
        "summary": "Waiting for Justin to accept the meeting",
        "workflow_id": None,
        "workflow_run_id": None,
        "expected_event": {"waitType": "event"},
        "idempotency_key": "goal_runtime:wait_until:abc",
        "extra_metadata": {"meetingId": "meeting_1"},
        "created_at": _now(),
        "updated_at": _now(),
    }
    data.update(overrides)
    return GoalContinuationData(**data)


def _snapshot() -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Book the meeting",
            status="waiting",
            version=4,
            created_at=_now(),
            updated_at=_now(),
        )
    )


def _event_wait_config() -> dict[str, Any]:
    return {
        "waitType": "event",
        "source": "calendar",
        "eventType": "event_updated",
        "eventFilter": {"filters": [{"field": "objectId", "operator": "equals", "value": "meeting_1"}]},
    }


async def test_request_goal_workflow_primitive_via_api_builds_graphql_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _execute_graphql(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return {
            "requestAgentflowGoalWorkflowPrimitive": {
                "entered": True,
                "reason": "entry_success",
                "instanceUuid": "inst_1",
                "journeyUuid": "journey_1",
            }
        }

    monkeypatch.setattr(goal_workflow_primitives, "execute_graphql", _execute_graphql)

    result = await request_goal_workflow_primitive_via_api(
        _continuation(),
        primitive="wait_until",
        config=_event_wait_config(),
        user_id="auth0|user_1",
    )

    assert result["instanceUuid"] == "inst_1"
    assert captured["args"][0] == "RequestAgentflowGoalWorkflowPrimitive"
    assert captured["args"][1] == goal_workflow_primitives.REQUEST_GOAL_WORKFLOW_PRIMITIVE_MUTATION
    assert captured["kwargs"] == {"tool_name": "goal_runtime_primitive", "prefer_internal_auth": True}
    assert captured["args"][2]["input"] == {
        "primitive": "wait_until",
        "continuationId": "gcont_1",
        "idempotencyKey": "goal_runtime:wait_until:abc",
        "userId": "auth0|user_1",
        "summary": "Waiting for Justin to accept the meeting",
        "config": _event_wait_config(),
        "metadata": {
            "conversationId": "conv_1",
            "expectedEvent": {"waitType": "event"},
            "goalId": "goal_1",
            "goalVersion": 3,
            "meetingId": "meeting_1",
            "primitive": "wait_until",
        },
    }


async def test_eval_wait_compile_uses_boundary_fixture_without_graphql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_graphql_client = AsyncMock(side_effect=AssertionError("eval wait must not acquire a live GraphQL client"))
    monkeypatch.setattr(graphql_helper, "get_graphql_client", get_graphql_client)

    set_conversation_id("conv_1")
    try:
        with fixture_scope("core"):
            first = await request_goal_workflow_primitive_via_api(
                _continuation(),
                primitive="wait_until",
                config=_event_wait_config(),
                user_id="auth0|user_1",
            )
            second = await request_goal_workflow_primitive_via_api(
                _continuation(),
                primitive="wait_until",
                config=_event_wait_config(),
                user_id="auth0|user_1",
            )
            other = await request_goal_workflow_primitive_via_api(
                _continuation(id="gcont_2"),
                primitive="wait_until",
                config=_event_wait_config(),
                user_id="auth0|user_1",
            )
    finally:
        set_conversation_id(None)

    assert first == second
    assert first["instanceUuid"] != other["instanceUuid"]
    assert first["journeyUuid"] != other["journeyUuid"]
    assert first["entered"] is True
    assert first["reason"] == "entry_success"
    assert first["instanceUuid"] != first["journeyUuid"]
    get_graphql_client.assert_not_awaited()


async def test_eval_wait_compile_rejects_fixture_set_without_workflow_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_graphql_client = AsyncMock(side_effect=AssertionError("eval wait must not acquire a live GraphQL client"))
    monkeypatch.setattr(graphql_helper, "get_graphql_client", get_graphql_client)

    with fixture_scope("demo"), pytest.raises(ToolError) as exc_info:
        await request_goal_workflow_primitive_via_api(
            _continuation(),
            primitive="wait_until",
            config=_event_wait_config(),
            user_id="auth0|user_1",
        )

    assert exc_info.value.error_type == "EVAL_GOAL_WORKFLOW_BOUNDARY_MISSING"
    get_graphql_client.assert_not_awaited()


async def test_request_goal_workflow_primitive_uses_current_goal_version_for_wait_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    updated_continuation = continuation.model_copy(update={"workflow_id": "journey_1", "workflow_run_id": "inst_1"})
    create_continuation = AsyncMock(return_value=continuation)
    request_via_api = AsyncMock(
        return_value={"entered": True, "reason": "entry_success", "instanceUuid": "inst_1", "journeyUuid": "journey_1"}
    )
    record_link = AsyncMock(return_value=updated_continuation)
    record_checkpoint = AsyncMock(return_value=_snapshot())
    close_continuation = AsyncMock()
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "create_continuation", create_continuation)
    monkeypatch.setattr(goal_workflow_primitives, "request_goal_workflow_primitive_via_api", request_via_api)
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "record_continuation_workflow_link", record_link)
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "get_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "close_continuation", close_continuation)

    payload = GoalContinuationCreate(
        goal_id="goal_1",
        summary="Waiting for Justin to accept the meeting",
        idempotency_key="goal_runtime:wait_until:abc",
    )

    result = await request_goal_workflow_primitive(
        payload,
        primitive="wait_until",
        config=_event_wait_config(),
        user_id="auth0|user_1",
    )

    create_continuation.assert_awaited_once_with(payload)
    request_via_api.assert_awaited_once_with(
        continuation,
        primitive="wait_until",
        config=_event_wait_config(),
        user_id="auth0|user_1",
    )
    record_link.assert_awaited_once_with("gcont_1", workflow_id="journey_1", workflow_run_id="inst_1")
    record_checkpoint.assert_awaited_once()
    goal_id, checkpoint = record_checkpoint.await_args.args
    assert goal_id == "goal_1"
    assert checkpoint.expected_version == 4
    assert checkpoint.outcome == "wait"
    assert checkpoint.actor_type == "workflow"
    assert checkpoint.actor_id == "inst_1"
    assert checkpoint.status_message == "Waiting for Justin to accept the meeting"
    assert checkpoint.idempotency_key == "goal_primitive_wait:gcont_1"
    assert checkpoint.metadata == {
        "continuation_id": "gcont_1",
        "primitive": "wait_until",
        "workflow_id": "journey_1",
        "workflow_run_id": "inst_1",
    }
    assert result.continuation is updated_continuation
    assert result.snapshot.goal.status == "waiting"
    close_continuation.assert_not_awaited()


async def test_delay_arms_internal_timer_without_calling_workflow_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation(
        summary="Wait two hours",
        wait_kind="delay",
        expected_event={},
        extra_metadata={"waitSignature": {"config": {"durationMs": 7_200_000}}},
    )
    request_via_api = AsyncMock()
    enqueue_timer = AsyncMock(return_value="timer_job_1")
    record_checkpoint = AsyncMock(return_value=_snapshot())
    monkeypatch.setattr(
        goal_workflow_primitives.GoalService,
        "create_continuation",
        AsyncMock(return_value=continuation),
    )
    monkeypatch.setattr(goal_workflow_primitives, "request_goal_workflow_primitive_via_api", request_via_api)
    monkeypatch.setattr(goal_workflow_primitives, "enqueue_goal_timer", enqueue_timer)
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "get_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "record_checkpoint", record_checkpoint)

    result = await request_goal_workflow_primitive(
        GoalContinuationCreate(
            goal_id="goal_1",
            summary="Wait two hours",
            wait_kind="delay",
            idempotency_key="goal_runtime:delay:abc",
            metadata={"waitSignature": {"config": {"durationMs": 7_200_000}}},
        ),
        primitive="delay",
        config={"durationMs": 7_200_000},
        user_id="auth0|user_1",
    )

    request_via_api.assert_not_awaited()
    enqueue_timer.assert_awaited_once_with(
        goal_id="goal_1",
        conversation_id="conv_1",
        continuation_id="gcont_1",
        branch_id="delay",
        reason="timer_fired",
        payload={"branch_id": "delay", "purpose": "Wait two hours"},
        user_id="auth0|user_1",
        run_after=datetime(2026, 6, 26, 14, 0, 0),
    )
    _, checkpoint = record_checkpoint.await_args.args
    assert checkpoint.actor_type == "system"
    assert checkpoint.actor_id == "goal_timer"
    assert checkpoint.metadata == {"continuation_id": "gcont_1", "primitive": "delay"}
    assert result.continuation is continuation


async def test_mixed_wait_arms_timer_and_compiles_only_the_event_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    full_config = {
        "branches": [
            {
                "id": "reply",
                "label": "Customer replied",
                **_event_wait_config(),
            },
            {
                "id": "check_in",
                "label": "Check in",
                "waitType": "timer",
                "durationValue": 2,
                "durationUnit": "hours",
            },
        ]
    }
    continuation = _continuation(
        extra_metadata={"waitSignature": {"config": full_config}},
        expected_event={"branches": [{"id": "reply", "waitType": "event"}]},
    )
    updated = continuation.model_copy(update={"workflow_id": "journey_1", "workflow_run_id": "inst_1"})
    request_via_api = AsyncMock(
        return_value={"entered": True, "reason": "entry_success", "instanceUuid": "inst_1", "journeyUuid": "journey_1"}
    )
    enqueue_timer = AsyncMock(return_value="timer_job_1")
    monkeypatch.setattr(
        goal_workflow_primitives.GoalService,
        "create_continuation",
        AsyncMock(return_value=continuation),
    )
    monkeypatch.setattr(goal_workflow_primitives, "request_goal_workflow_primitive_via_api", request_via_api)
    monkeypatch.setattr(
        goal_workflow_primitives.GoalService,
        "record_continuation_workflow_link",
        AsyncMock(return_value=updated),
    )
    monkeypatch.setattr(goal_workflow_primitives, "enqueue_goal_timer", enqueue_timer)
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "get_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(
        goal_workflow_primitives.GoalService,
        "record_checkpoint",
        AsyncMock(return_value=_snapshot()),
    )

    await request_goal_workflow_primitive(
        GoalContinuationCreate(
            goal_id="goal_1",
            summary=continuation.summary,
            idempotency_key=continuation.idempotency_key or "wait_1",
            metadata=continuation.extra_metadata,
        ),
        primitive="wait_for_any",
        config=full_config,
        user_id="auth0|user_1",
    )

    request_via_api.assert_awaited_once_with(
        continuation,
        primitive="wait_until",
        config=_event_wait_config(),
        user_id="auth0|user_1",
    )
    enqueue_timer.assert_awaited_once_with(
        goal_id="goal_1",
        conversation_id="conv_1",
        continuation_id="gcont_1",
        branch_id="check_in",
        reason="timer_fired",
        payload={"branch_id": "check_in", "purpose": continuation.summary},
        user_id="auth0|user_1",
        run_after=datetime(2026, 6, 26, 14, 0, 0),
    )


async def test_request_goal_workflow_primitive_reuses_existing_workflow_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation(workflow_id="journey_1", workflow_run_id="inst_1", goal_version=4)
    create_continuation = AsyncMock(return_value=continuation)
    request_via_api = AsyncMock()
    record_link = AsyncMock()
    record_checkpoint = AsyncMock(return_value=_snapshot())
    close_continuation = AsyncMock()
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "create_continuation", create_continuation)
    monkeypatch.setattr(goal_workflow_primitives, "request_goal_workflow_primitive_via_api", request_via_api)
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "record_continuation_workflow_link", record_link)
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "get_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "close_continuation", close_continuation)

    result = await request_goal_workflow_primitive(
        GoalContinuationCreate(
            goal_id="goal_1",
            summary="Waiting for Justin to accept the meeting",
            idempotency_key="goal_runtime:wait_until:abc",
        ),
        primitive="wait_until",
        config=_event_wait_config(),
        user_id="auth0|user_1",
    )

    request_via_api.assert_not_awaited()
    record_link.assert_not_awaited()
    record_checkpoint.assert_awaited_once()
    assert result.continuation is continuation
    close_continuation.assert_not_awaited()


async def test_request_goal_workflow_primitive_closes_continuation_when_api_start_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    create_continuation = AsyncMock(return_value=continuation)
    request_via_api = AsyncMock(side_effect=ToolError("API unavailable", tool_name="goal_runtime_primitive"))
    close_continuation = AsyncMock()
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "create_continuation", create_continuation)
    monkeypatch.setattr(goal_workflow_primitives, "request_goal_workflow_primitive_via_api", request_via_api)
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "close_continuation", close_continuation)

    with pytest.raises(ToolError, match="API unavailable"):
        await request_goal_workflow_primitive(
            GoalContinuationCreate(
                goal_id="goal_1",
                summary="Waiting for Justin to accept the meeting",
                idempotency_key="goal_runtime:wait_until:abc",
            ),
            primitive="wait_until",
            config=_event_wait_config(),
            user_id="auth0|user_1",
        )

    close_continuation.assert_awaited_once_with("gcont_1", status="failed")


async def test_request_goal_workflow_primitive_closes_continuation_when_api_rejects_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    create_continuation = AsyncMock(return_value=continuation)
    request_via_api = AsyncMock(
        side_effect=ToolError(
            "Goal workflow primitive entry failed: disabled",
            tool_name="goal_runtime_primitive",
            error_type="GOAL_WORKFLOW_PRIMITIVE_ENTRY_FAILED",
        )
    )
    close_continuation = AsyncMock()
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "create_continuation", create_continuation)
    monkeypatch.setattr(goal_workflow_primitives, "request_goal_workflow_primitive_via_api", request_via_api)
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "close_continuation", close_continuation)

    with pytest.raises(ToolError, match="entry failed"):
        await request_goal_workflow_primitive(
            GoalContinuationCreate(
                goal_id="goal_1",
                summary="Waiting for Justin to accept the meeting",
                idempotency_key="goal_runtime:wait_until:abc",
            ),
            primitive="wait_until",
            config=_event_wait_config(),
            user_id="auth0|user_1",
        )

    close_continuation.assert_awaited_once_with("gcont_1", status="failed")


async def test_request_goal_workflow_primitive_cancels_captured_run_when_link_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    monkeypatch.setattr(
        goal_workflow_primitives.GoalService,
        "create_continuation",
        AsyncMock(return_value=continuation),
    )
    monkeypatch.setattr(
        goal_workflow_primitives,
        "request_goal_workflow_primitive_via_api",
        AsyncMock(
            return_value={
                "entered": True,
                "reason": "entry_success",
                "instanceUuid": "inst_1",
                "journeyUuid": "journey_1",
            }
        ),
    )
    monkeypatch.setattr(
        goal_workflow_primitives.GoalService,
        "record_continuation_workflow_link",
        AsyncMock(side_effect=GoalServiceError("database unavailable")),
    )
    cancel_workflow = AsyncMock()
    close_continuation = AsyncMock()
    monkeypatch.setattr(goal_workflow_primitives, "cancel_goal_workflow_instance", cancel_workflow)
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "close_continuation", close_continuation)

    with pytest.raises(GoalServiceError, match="database unavailable"):
        await request_goal_workflow_primitive(
            GoalContinuationCreate(
                goal_id="goal_1",
                summary="Waiting for Justin to accept the meeting",
                idempotency_key="goal_runtime:wait_until:abc",
            ),
            primitive="wait_until",
            config=_event_wait_config(),
            user_id="auth0|user_1",
        )

    cancel_workflow.assert_awaited_once_with(
        workflow_run_id="inst_1",
        reason="AgentFlow goal workflow primitive setup failed before a wait checkpoint was recorded.",
    )
    close_continuation.assert_awaited_once_with("gcont_1", status="failed")


async def test_request_goal_workflow_primitive_requires_idempotency_key() -> None:
    with pytest.raises(ValidationError, match="idempotency_key"):
        GoalContinuationCreate(goal_id="goal_1", summary="Waiting for Justin to accept the meeting")


async def test_request_goal_workflow_primitive_closes_continuation_when_checkpoint_fails_after_workflow_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    updated_continuation = continuation.model_copy(update={"workflow_id": "journey_1", "workflow_run_id": "inst_1"})
    monkeypatch.setattr(
        goal_workflow_primitives.GoalService, "create_continuation", AsyncMock(return_value=continuation)
    )
    monkeypatch.setattr(
        goal_workflow_primitives,
        "request_goal_workflow_primitive_via_api",
        AsyncMock(
            return_value={
                "entered": True,
                "reason": "entry_success",
                "instanceUuid": "inst_1",
                "journeyUuid": "journey_1",
            }
        ),
    )
    monkeypatch.setattr(
        goal_workflow_primitives.GoalService,
        "record_continuation_workflow_link",
        AsyncMock(return_value=updated_continuation),
    )
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "get_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(
        goal_workflow_primitives.GoalService,
        "record_checkpoint",
        AsyncMock(side_effect=GoalServiceError("stale goal version")),
    )
    close_continuation = AsyncMock()
    cancel_workflow = AsyncMock()
    monkeypatch.setattr(goal_workflow_primitives.GoalService, "close_continuation", close_continuation)
    monkeypatch.setattr(goal_workflow_primitives, "cancel_goal_workflow_instance", cancel_workflow)

    with pytest.raises(GoalServiceError, match="stale goal version"):
        await request_goal_workflow_primitive(
            GoalContinuationCreate(
                goal_id="goal_1",
                summary="Waiting for Justin to accept the meeting",
                idempotency_key="goal_runtime:wait_until:abc",
            ),
            primitive="wait_until",
            config=_event_wait_config(),
            user_id="auth0|user_1",
        )

    cancel_workflow.assert_not_awaited()
    close_continuation.assert_awaited_once_with("gcont_1", status="failed")
