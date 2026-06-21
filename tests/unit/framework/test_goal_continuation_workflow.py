from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.exceptions import ToolError
from framework.goals.models import GoalContinuationCreate, GoalContinuationData, GoalRunData, GoalSnapshot
from framework.services import goal_continuation_workflow
from framework.services.goal_continuation_workflow import (
    fire_goal_continuation_workflow_via_api,
    list_goal_continuation_workflows_via_api,
    request_goal_continuation_workflow,
    resolve_goal_continuation_workflow,
)
from framework.services.goal_service import GoalServiceError

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 19, 12, 0, 0)


def _continuation(**overrides: Any) -> GoalContinuationData:
    data: dict[str, Any] = {
        "id": "gcont_1",
        "goal_id": "goal_1",
        "conversation_id": "conv_1",
        "goal_version": 3,
        "status": "active",
        "summary": "Waiting for Contact A to reply",
        "workflow_id": "journey_1",
        "workflow_run_id": None,
        "expected_event": {"eventType": "email_received"},
        "idempotency_key": "wait_reply_1",
        "extra_metadata": {"contactId": "contact_1"},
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
            objective="Book a meeting with Contact A",
            status="waiting",
            version=4,
            created_at=_now(),
            updated_at=_now(),
        )
    )


async def test_list_goal_continuation_workflows_filters_active_tagged_journeys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _execute_graphql(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return {
            "journeys": [
                {
                    "uuid": "journey_2",
                    "name": "Wait for account event",
                    "objectType": "accounts",
                    "workflowType": "DETERMINISTIC",
                    "status": "ACTIVE",
                    "metadata": {
                        "agentflowGoalContinuation": {
                            "key": "wait_for_account_event",
                            "requiresObjectId": False,
                        }
                    },
                },
                {
                    "uuid": "journey_1",
                    "name": "Wait for contact reply",
                    "objectType": "contacts",
                    "workflowType": "DETERMINISTIC",
                    "status": "ACTIVE",
                    "metadata": {
                        "agentflowGoalContinuation": {
                            "key": "wait_for_contact_reply",
                            "description": "Waits for a reply from the contact.",
                            "requiresObjectId": True,
                            "expectedEvent": {"eventType": "email_received"},
                        }
                    },
                },
                {
                    "uuid": "journey_3",
                    "name": "Draft continuation",
                    "objectType": "contacts",
                    "workflowType": "DETERMINISTIC",
                    "status": "DRAFT",
                    "metadata": {"agentflowGoalContinuation": {"key": "draft_wait"}},
                },
                {
                    "uuid": "journey_4",
                    "name": "Ordinary workflow",
                    "objectType": "contacts",
                    "workflowType": "DETERMINISTIC",
                    "status": "ACTIVE",
                    "metadata": {"automation_source": "agentflow_workflow"},
                },
            ]
        }

    monkeypatch.setattr(goal_continuation_workflow, "execute_graphql", _execute_graphql)

    workflows = await list_goal_continuation_workflows_via_api()

    assert captured["args"][0] == "ListGoalContinuationWorkflows"
    assert captured["args"][1] == goal_continuation_workflow.LIST_GOAL_CONTINUATION_WORKFLOWS_QUERY
    assert captured["kwargs"] == {"tool_name": "goal_continuation"}
    assert [workflow.key for workflow in workflows] == ["wait_for_account_event", "wait_for_contact_reply"]
    assert workflows[0].requires_object_id is False
    assert workflows[1].workflow_id == "journey_1"
    assert workflows[1].requires_object_id is True
    assert workflows[1].expected_event == {"eventType": "email_received"}


async def test_list_goal_continuation_workflows_requires_explicit_object_id_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _execute_graphql(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "journeys": [
                {
                    "uuid": "journey_1",
                    "name": "Wait for contact reply",
                    "objectType": "contacts",
                    "workflowType": "DETERMINISTIC",
                    "status": "ACTIVE",
                    "metadata": {"agentflowGoalContinuation": {"key": "wait_for_contact_reply"}},
                }
            ]
        }

    monkeypatch.setattr(goal_continuation_workflow, "execute_graphql", _execute_graphql)

    with pytest.raises(ToolError, match="requiresObjectId must be a boolean"):
        await list_goal_continuation_workflows_via_api()


async def test_list_goal_continuation_workflows_rejects_non_boolean_object_id_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _execute_graphql(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "journeys": [
                {
                    "uuid": "journey_1",
                    "name": "Wait for contact reply",
                    "objectType": "contacts",
                    "workflowType": "DETERMINISTIC",
                    "status": "ACTIVE",
                    "metadata": {
                        "agentflowGoalContinuation": {
                            "key": "wait_for_contact_reply",
                            "requiresObjectId": "false",
                        }
                    },
                }
            ]
        }

    monkeypatch.setattr(goal_continuation_workflow, "execute_graphql", _execute_graphql)

    with pytest.raises(ToolError, match="requiresObjectId must be a boolean"):
        await list_goal_continuation_workflows_via_api()


async def test_resolve_goal_continuation_workflow_rejects_missing_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        goal_continuation_workflow,
        "list_goal_continuation_workflows_via_api",
        AsyncMock(return_value=[]),
    )

    with pytest.raises(ToolError, match="No active goal continuation option found"):
        await resolve_goal_continuation_workflow("wait_for_contact_reply")


async def test_resolve_goal_continuation_workflow_rejects_duplicate_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = goal_continuation_workflow.GoalContinuationWorkflow(
        key="wait_for_contact_reply",
        workflow_id="journey_1",
        name="Wait for contact reply",
        description=None,
        object_type="contacts",
        workflow_type="DETERMINISTIC",
        requires_object_id=False,
        expected_event={},
    )
    monkeypatch.setattr(
        goal_continuation_workflow,
        "list_goal_continuation_workflows_via_api",
        AsyncMock(return_value=[workflow, workflow]),
    )

    with pytest.raises(ToolError, match="Multiple active goal continuation options"):
        await resolve_goal_continuation_workflow("wait_for_contact_reply")


async def test_fire_goal_continuation_workflow_enters_api_with_object_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _execute_graphql(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return {"fireDirectEntry": {"entered": True, "reason": "entry_success", "instanceUuid": "inst_1"}}

    monkeypatch.setattr(goal_continuation_workflow, "execute_graphql", _execute_graphql)

    result = await fire_goal_continuation_workflow_via_api(
        _continuation(),
        user_id="auth0|user_1",
        object_id="contact_1",
    )

    assert result["instanceUuid"] == "inst_1"
    assert captured["args"][0] == "FireGoalContinuationWorkflow"
    assert captured["args"][1] == goal_continuation_workflow.FIRE_GOAL_CONTINUATION_WORKFLOW_MUTATION
    assert captured["kwargs"] == {"tool_name": "goal_continuation", "prefer_internal_auth": True}
    input_payload = captured["args"][2]["input"]
    assert input_payload == {
        "journeyUuid": "journey_1",
        "objectId": "contact_1",
        "triggerContext": {
            "agentflowGoalContinuation": {
                "continuationId": "gcont_1",
                "idempotencyKey": "wait_reply_1",
                "metadata": {
                    "contactId": "contact_1",
                    "conversationId": "conv_1",
                    "expectedEvent": {"eventType": "email_received"},
                    "goalId": "goal_1",
                    "goalVersion": 3,
                },
                "summary": "Waiting for Contact A to reply",
                "userId": "auth0|user_1",
            }
        },
    }


async def test_fire_goal_continuation_workflow_can_target_object_backed_journey(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _execute_graphql(*args: Any, **_kwargs: Any) -> dict[str, Any]:
        captured["variables"] = args[2]
        return {"fireDirectEntry": {"entered": True, "reason": "entry_success", "instanceUuid": "inst_1"}}

    monkeypatch.setattr(goal_continuation_workflow, "execute_graphql", _execute_graphql)

    await fire_goal_continuation_workflow_via_api(
        _continuation(),
        user_id="auth0|user_1",
        object_id="contact_1",
    )

    assert captured["variables"]["input"]["objectId"] == "contact_1"


async def test_fire_goal_continuation_workflow_accepts_duplicate_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _execute_graphql(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"fireDirectEntry": {"entered": False, "reason": "duplicate_entry", "instanceUuid": "inst_1"}}

    monkeypatch.setattr(goal_continuation_workflow, "execute_graphql", _execute_graphql)

    result = await fire_goal_continuation_workflow_via_api(
        _continuation(),
        user_id="auth0|user_1",
        object_id="contact_1",
    )

    assert result["reason"] == "duplicate_entry"


async def test_fire_goal_continuation_workflow_rejects_unaccepted_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _execute_graphql(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"fireDirectEntry": {"entered": False, "reason": "journey_not_active"}}

    monkeypatch.setattr(goal_continuation_workflow, "execute_graphql", _execute_graphql)

    with pytest.raises(ToolError, match="journey_not_active"):
        await fire_goal_continuation_workflow_via_api(
            _continuation(),
            user_id="auth0|user_1",
            object_id="contact_1",
        )


async def test_fire_goal_continuation_workflow_requires_instance_uuid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _execute_graphql(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"fireDirectEntry": {"entered": True, "reason": "entry_success"}}

    monkeypatch.setattr(goal_continuation_workflow, "execute_graphql", _execute_graphql)

    with pytest.raises(ToolError, match="missing instanceUuid"):
        await fire_goal_continuation_workflow_via_api(
            _continuation(),
            user_id="auth0|user_1",
            object_id="contact_1",
        )


async def test_request_goal_continuation_workflow_creates_then_enters_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    updated_continuation = continuation.model_copy(update={"workflow_run_id": "inst_1"})
    create_continuation = AsyncMock(return_value=continuation)
    fire_workflow = AsyncMock(return_value={"entered": True, "reason": "entry_success", "instanceUuid": "inst_1"})
    record_workflow_run = AsyncMock(return_value=updated_continuation)
    record_checkpoint = AsyncMock(return_value=_snapshot())
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "create_continuation", create_continuation)
    monkeypatch.setattr(
        goal_continuation_workflow.GoalService,
        "record_continuation_workflow_run_id",
        record_workflow_run,
    )
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_continuation_workflow, "fire_goal_continuation_workflow_via_api", fire_workflow)

    payload = GoalContinuationCreate(
        goal_id="goal_1",
        summary="Waiting for Contact A to reply",
        workflow_id="journey_1",
        idempotency_key="wait_reply_1",
    )

    result = await request_goal_continuation_workflow(payload, user_id="auth0|user_1", object_id="contact_1")

    create_continuation.assert_awaited_once_with(payload)
    fire_workflow.assert_awaited_once_with(continuation, user_id="auth0|user_1", object_id="contact_1")
    record_workflow_run.assert_awaited_once_with("gcont_1", "inst_1")
    record_checkpoint.assert_awaited_once()
    goal_id, checkpoint = record_checkpoint.await_args.args
    assert goal_id == "goal_1"
    assert checkpoint.expected_version == 3
    assert checkpoint.outcome == "wait"
    assert checkpoint.actor_type == "workflow"
    assert checkpoint.actor_id == "inst_1"
    assert checkpoint.status_message == "Waiting for Contact A to reply"
    assert checkpoint.idempotency_key == "goal_continuation_wait:gcont_1"
    assert result.continuation is updated_continuation
    assert result.workflow_entry == {"entered": True, "reason": "entry_success", "instanceUuid": "inst_1"}
    assert result.snapshot.goal.status == "waiting"


async def test_request_goal_continuation_workflow_reuses_existing_workflow_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation(workflow_run_id="inst_1", goal_version=4)
    create_continuation = AsyncMock(return_value=continuation)
    fire_workflow = AsyncMock()
    record_workflow_run = AsyncMock()
    record_checkpoint = AsyncMock(return_value=_snapshot())
    close_continuation = AsyncMock()
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "create_continuation", create_continuation)
    monkeypatch.setattr(
        goal_continuation_workflow.GoalService,
        "record_continuation_workflow_run_id",
        record_workflow_run,
    )
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "close_continuation", close_continuation)
    monkeypatch.setattr(goal_continuation_workflow, "fire_goal_continuation_workflow_via_api", fire_workflow)

    payload = GoalContinuationCreate(
        goal_id="goal_1",
        summary="Waiting for Contact A to reply",
        workflow_id="journey_1",
        idempotency_key="wait_reply_1",
    )

    result = await request_goal_continuation_workflow(payload, user_id="auth0|user_1", object_id="contact_1")

    create_continuation.assert_awaited_once_with(payload)
    fire_workflow.assert_not_awaited()
    record_workflow_run.assert_not_awaited()
    record_checkpoint.assert_awaited_once()
    goal_id, checkpoint = record_checkpoint.await_args.args
    assert goal_id == "goal_1"
    assert checkpoint.expected_version == 4
    assert checkpoint.actor_id == "inst_1"
    assert result.continuation is continuation
    assert result.workflow_entry == {
        "entered": True,
        "reason": "existing_continuation",
        "instanceUuid": "inst_1",
        "journeyUuid": "journey_1",
    }
    close_continuation.assert_not_awaited()


async def test_request_goal_continuation_workflow_closes_continuation_when_entry_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    error = ToolError("Journey is not active", tool_name="goal_continuation")
    create_continuation = AsyncMock(return_value=continuation)
    fire_workflow = AsyncMock(side_effect=error)
    close_continuation = AsyncMock(return_value=continuation.model_copy(update={"status": "failed"}))
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "create_continuation", create_continuation)
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "close_continuation", close_continuation)
    monkeypatch.setattr(goal_continuation_workflow, "fire_goal_continuation_workflow_via_api", fire_workflow)

    payload = GoalContinuationCreate(
        goal_id="goal_1",
        summary="Waiting for Contact A to reply",
        workflow_id="journey_1",
        idempotency_key="wait_reply_1",
    )

    with pytest.raises(ToolError, match="Journey is not active"):
        await request_goal_continuation_workflow(payload, user_id="auth0|user_1", object_id="contact_1")

    create_continuation.assert_awaited_once_with(payload)
    fire_workflow.assert_awaited_once_with(continuation, user_id="auth0|user_1", object_id="contact_1")
    close_continuation.assert_awaited_once_with("gcont_1", status="failed")


async def test_request_goal_continuation_workflow_closes_continuation_when_entry_lacks_run_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    create_continuation = AsyncMock(return_value=continuation)
    fire_workflow = AsyncMock(return_value={"entered": True, "reason": "entry_success"})
    close_continuation = AsyncMock(return_value=continuation.model_copy(update={"status": "failed"}))
    record_workflow_run = AsyncMock()
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "create_continuation", create_continuation)
    monkeypatch.setattr(
        goal_continuation_workflow.GoalService,
        "record_continuation_workflow_run_id",
        record_workflow_run,
    )
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "close_continuation", close_continuation)
    monkeypatch.setattr(goal_continuation_workflow, "fire_goal_continuation_workflow_via_api", fire_workflow)

    payload = GoalContinuationCreate(
        goal_id="goal_1",
        summary="Waiting for Contact A to reply",
        workflow_id="journey_1",
        idempotency_key="wait_reply_1",
    )

    with pytest.raises(ToolError, match="missing instanceUuid"):
        await request_goal_continuation_workflow(payload, user_id="auth0|user_1", object_id="contact_1")

    close_continuation.assert_awaited_once_with("gcont_1", status="failed")
    record_workflow_run.assert_not_awaited()


async def test_request_goal_continuation_workflow_closes_continuation_when_run_id_persist_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    create_continuation = AsyncMock(return_value=continuation)
    fire_workflow = AsyncMock(return_value={"entered": True, "reason": "entry_success", "instanceUuid": "inst_1"})
    record_workflow_run = AsyncMock(side_effect=GoalServiceError("Continuation is not active"))
    record_checkpoint = AsyncMock()
    close_continuation = AsyncMock(return_value=continuation.model_copy(update={"status": "failed"}))
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "create_continuation", create_continuation)
    monkeypatch.setattr(
        goal_continuation_workflow.GoalService,
        "record_continuation_workflow_run_id",
        record_workflow_run,
    )
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "close_continuation", close_continuation)
    monkeypatch.setattr(goal_continuation_workflow, "fire_goal_continuation_workflow_via_api", fire_workflow)

    payload = GoalContinuationCreate(
        goal_id="goal_1",
        summary="Waiting for Contact A to reply",
        workflow_id="journey_1",
        idempotency_key="wait_reply_1",
    )

    with pytest.raises(GoalServiceError, match="not active"):
        await request_goal_continuation_workflow(payload, user_id="auth0|user_1", object_id="contact_1")

    record_workflow_run.assert_awaited_once_with("gcont_1", "inst_1")
    record_checkpoint.assert_not_awaited()
    close_continuation.assert_awaited_once_with("gcont_1", status="failed")


async def test_request_goal_continuation_workflow_closes_continuation_when_wait_checkpoint_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    updated_continuation = continuation.model_copy(update={"workflow_run_id": "inst_1"})
    create_continuation = AsyncMock(return_value=continuation)
    fire_workflow = AsyncMock(return_value={"entered": True, "reason": "entry_success", "instanceUuid": "inst_1"})
    record_workflow_run = AsyncMock(return_value=updated_continuation)
    record_checkpoint = AsyncMock(side_effect=GoalServiceError("Goal version conflict"))
    close_continuation = AsyncMock(return_value=updated_continuation.model_copy(update={"status": "failed"}))
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "create_continuation", create_continuation)
    monkeypatch.setattr(
        goal_continuation_workflow.GoalService,
        "record_continuation_workflow_run_id",
        record_workflow_run,
    )
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "close_continuation", close_continuation)
    monkeypatch.setattr(goal_continuation_workflow, "fire_goal_continuation_workflow_via_api", fire_workflow)

    payload = GoalContinuationCreate(
        goal_id="goal_1",
        summary="Waiting for Contact A to reply",
        workflow_id="journey_1",
        idempotency_key="wait_reply_1",
    )

    with pytest.raises(GoalServiceError, match="Goal version conflict"):
        await request_goal_continuation_workflow(payload, user_id="auth0|user_1", object_id="contact_1")

    record_workflow_run.assert_awaited_once_with("gcont_1", "inst_1")
    record_checkpoint.assert_awaited_once()
    close_continuation.assert_awaited_once_with("gcont_1", status="failed")


async def test_request_goal_continuation_workflow_closes_continuation_when_checkpoint_does_not_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    continuation = _continuation()
    updated_continuation = continuation.model_copy(update={"workflow_run_id": "inst_1"})
    create_continuation = AsyncMock(return_value=continuation)
    fire_workflow = AsyncMock(return_value={"entered": True, "reason": "entry_success", "instanceUuid": "inst_1"})
    record_workflow_run = AsyncMock(return_value=updated_continuation)
    record_checkpoint = AsyncMock(
        return_value=GoalSnapshot(
            goal=GoalRunData(
                id="goal_1",
                conversation_id="conv_1",
                objective="Book a meeting with Contact A",
                status="in_progress",
                version=4,
                created_at=_now(),
                updated_at=_now(),
            )
        )
    )
    close_continuation = AsyncMock(return_value=updated_continuation.model_copy(update={"status": "failed"}))
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "create_continuation", create_continuation)
    monkeypatch.setattr(
        goal_continuation_workflow.GoalService,
        "record_continuation_workflow_run_id",
        record_workflow_run,
    )
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "close_continuation", close_continuation)
    monkeypatch.setattr(goal_continuation_workflow, "fire_goal_continuation_workflow_via_api", fire_workflow)

    payload = GoalContinuationCreate(
        goal_id="goal_1",
        summary="Waiting for Contact A to reply",
        workflow_id="journey_1",
        idempotency_key="wait_reply_1",
    )

    with pytest.raises(GoalServiceError, match="did not mark the goal as waiting"):
        await request_goal_continuation_workflow(payload, user_id="auth0|user_1", object_id="contact_1")

    close_continuation.assert_awaited_once_with("gcont_1", status="failed")


async def test_request_goal_continuation_workflow_requires_workflow_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_continuation = AsyncMock()
    monkeypatch.setattr(goal_continuation_workflow.GoalService, "create_continuation", create_continuation)

    with pytest.raises(ToolError, match="workflow_id is required"):
        await request_goal_continuation_workflow(
            GoalContinuationCreate(goal_id="goal_1", summary="Waiting for reply"),
            user_id="auth0|user_1",
        )

    create_continuation.assert_not_awaited()
