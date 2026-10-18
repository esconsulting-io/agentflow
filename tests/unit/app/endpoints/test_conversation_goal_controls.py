from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.endpoints import cancellation, conversations
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from app.schemas.goals import GoalActionRequest
from framework import cancellation as cancellation_registry
from framework.cancellation import OperationCancelled
from framework.goals.feature_policy import GoalFeatureDisabledError
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.models.question_models import QuestionItem, QuestionRequest
from framework.services import question_manager as question_manager_module
from framework.services.goal_background_run_guard import GoalBackgroundRunInFlightError
from framework.services.question_manager import QuestionManager
from framework.utils import conversation_serializer
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory
from tools.internal.ask_question import _wait_for_response_or_cancellation

pytestmark = [pytest.mark.unit, pytest.mark.fast]

CONVERSATION_ID = RealTestDataFactory.create_unique_id("goal-control-conversation")
GOAL_ID = RealTestDataFactory.create_unique_id("goal-control")
USER_ID = canonical_test_user_id(f"auth0|{RealTestDataFactory.create_unique_id('goal-controller')}")


async def test_cancelling_waiting_question_releases_waiter_and_conversation_mutex(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = RealTestDataFactory.create_unique_id("question-root")
    monkeypatch.setattr(cancellation_registry, "_write_distributed_active_call", AsyncMock(return_value=False))
    monkeypatch.setattr(cancellation_registry, "_read_distributed_active_call", AsyncMock(return_value=None))
    monkeypatch.setattr(cancellation_registry, "_delete_distributed_active_call", AsyncMock())
    monkeypatch.setattr(cancellation_registry, "_set_distributed_cancel", AsyncMock(return_value=False))
    monkeypatch.setattr(conversation_serializer, "get_shared_redis", AsyncMock(return_value=None))
    monkeypatch.setattr(question_manager_module, "get_shared_redis", AsyncMock(return_value=None))
    monkeypatch.setattr(cancellation, "_safe_mark_children_cancelled", AsyncMock())

    async def list_runs(_conversation_id, *, statuses):
        if "waiting_for_user" not in statuses:
            return []
        return [SimpleNamespace(root_call_id=root, status="waiting_for_user", metadata={})]

    monkeypatch.setattr(cancellation.ConversationService, "list_runs", list_runs)
    manager = QuestionManager()
    request = QuestionRequest(
        tool_name="ask_question",
        user_id=USER_ID,
        conversation_id=CONVERSATION_ID,
        questions=[QuestionItem(id="when", prompt="When should it run?", allow_freeform=True)],
    )
    future = manager.register_request(request)
    entered = asyncio.Event()
    token = await cancellation_registry.register_call(root, tenant="syncly", user_id=USER_ID)

    async def original_turn():
        try:
            async with conversation_serializer.serialize_conversation_follow_up(
                tenant_id="syncly",
                conversation_id=CONVERSATION_ID,
            ):
                entered.set()
                await _wait_for_response_or_cancellation(
                    response_future=future,
                    cancellation_token=token,
                    manager=manager,
                    request_id=request.id,
                    call_id=root,
                )
        finally:
            await cancellation_registry.deregister_call(root)

    task = asyncio.create_task(original_turn())
    try:
        await entered.wait()
        cancelled = await cancellation.cancel_active_runs_for_conversation(
            CONVERSATION_ID,
            tenant="syncly",
            user_id=USER_ID,
            require_settled=True,
        )
        assert cancelled == [root]
        with pytest.raises(OperationCancelled):
            await task
        assert future.cancelled()
        assert manager._pending_questions == {}
        async with conversation_serializer.serialize_conversation_follow_up(
            tenant_id="syncly",
            conversation_id=CONVERSATION_ID,
            wait_seconds=0,
        ):
            assert token.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await manager.cancel_request(request.id)


@pytest.mark.parametrize("origin_type", [None, "goal_progress"])
async def test_cancels_waiting_user_runs_without_touching_terminal_or_other_origin_runs(
    monkeypatch: pytest.MonkeyPatch, origin_type: str | None
) -> None:
    root = RealTestDataFactory.create_unique_id("waiting-root")
    terminal_root = RealTestDataFactory.create_unique_id("finished-root")
    other_root = RealTestDataFactory.create_unique_id("other-origin-root")
    runs = [
        SimpleNamespace(root_call_id=root, status="waiting_for_user", metadata={"origin_type": "goal_progress"}),
        SimpleNamespace(root_call_id=terminal_root, status="completed", metadata={"origin_type": "goal_progress"}),
        SimpleNamespace(root_call_id=other_root, status="running", metadata={"origin_type": "user_chat"}),
    ]

    async def list_runs(_conversation_id, *, statuses):
        return [run for run in runs if run.status in statuses]

    monkeypatch.setattr(cancellation.ConversationService, "list_runs", list_runs)
    cancel = AsyncMock(return_value=True)
    monkeypatch.setattr(cancellation, "cancel_call", cancel)
    monkeypatch.setattr(cancellation, "_safe_mark_children_cancelled", AsyncMock())
    monkeypatch.setattr(cancellation, "wait_for_call_inactive", AsyncMock(return_value=True))

    result = await cancellation.cancel_active_runs_for_conversation(
        CONVERSATION_ID, tenant="syncly", user_id=USER_ID, origin_type=origin_type
    )

    assert root in result
    assert terminal_root not in result
    assert (other_root in result) is (origin_type is None)
    cancel.assert_any_await(root, tenant="syncly", user_id=USER_ID)


@pytest.mark.parametrize("delivered", [True, False])
async def test_replacement_requires_confirmed_cancellation_settlement(
    monkeypatch: pytest.MonkeyPatch, delivered: bool
) -> None:
    root = RealTestDataFactory.create_unique_id("unsettled-root")
    monkeypatch.setattr(
        cancellation.ConversationService,
        "list_runs",
        AsyncMock(
            return_value=[
                SimpleNamespace(root_call_id=root, metadata={}, status="waiting_for_user"),
            ]
        ),
    )
    monkeypatch.setattr(cancellation, "cancel_call", AsyncMock(return_value=delivered))
    monkeypatch.setattr(cancellation, "_safe_mark_children_cancelled", AsyncMock())
    monkeypatch.setattr(cancellation, "wait_for_call_inactive", AsyncMock(return_value=False))
    with pytest.raises(HTTPException) as error:
        await cancellation.cancel_active_runs_for_conversation(
            CONVERSATION_ID,
            tenant="syncly",
            user_id=USER_ID,
            require_settled=True,
        )
    assert error.value.status_code == 409
    assert "cancellation" in error.value.detail.lower()


def _user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=USER_ID,
        tenant_name="syncly",
    )


def _snapshot(status: str = "waiting", *, version: int = 3) -> GoalSnapshot:
    now = datetime(2026, 7, 27, 12, 0, 0)
    return GoalSnapshot(
        goal=GoalRunData(
            id=GOAL_ID,
            conversation_id=CONVERSATION_ID,
            objective="Book the meeting",
            status=status,
            version=version,
            created_by_user_id=_user().user_id,
            created_at=now,
            updated_at=now,
        )
    )


def _allow_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conversations, "require_goal_feature_enabled", lambda _tenant: None)
    monkeypatch.setattr(conversations, "require_conversation_access", AsyncMock(return_value=None))
    monkeypatch.setattr(
        conversations.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(id=CONVERSATION_ID, agent_id="MainAgent")),
    )


async def test_cancel_conversation_goal_uses_user_checkpoint_action(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_endpoint(monkeypatch)
    cancelled = _snapshot("cancelled", version=4)
    cancel = AsyncMock(return_value=cancelled)
    overview = SimpleNamespace(goal=SimpleNamespace(status="cancelled"))
    monkeypatch.setattr(conversations.GoalService, "cancel_conversation_goal", cancel)
    monkeypatch.setattr(conversations, "_goal_overview_for_snapshot", AsyncMock(return_value=overview))
    cancel_runs = AsyncMock(return_value=[])
    monkeypatch.setattr(conversations, "cancel_active_runs_for_conversation", cancel_runs)

    result = await conversations.cancel_conversation_goal(
        GoalActionRequest(status_message="No longer needed."),
        conversation_id=CONVERSATION_ID,
        current_user=_user(),
    )

    assert result is overview
    cancel.assert_awaited_once_with(
        CONVERSATION_ID,
        user_id=_user().user_id,
        status_message="No longer needed.",
    )
    cancel_runs.assert_awaited_once_with(
        CONVERSATION_ID,
        tenant="syncly",
        user_id=_user().user_id,
        origin_type="goal_progress",
    )


async def test_goal_cancel_targets_only_hidden_goal_progress_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    interactive_root_call_id = RealTestDataFactory.create_unique_id("interactive-root")
    goal_root_call_id = RealTestDataFactory.create_unique_id("goal-root")
    monkeypatch.setattr(
        cancellation.ConversationService,
        "list_runs",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    root_call_id=interactive_root_call_id,
                    metadata={"origin_type": "user_chat"},
                ),
                SimpleNamespace(
                    root_call_id=goal_root_call_id,
                    metadata={"origin_type": "goal_progress"},
                ),
            ]
        ),
    )
    cancel_call = AsyncMock(return_value=True)
    monkeypatch.setattr(cancellation, "cancel_call", cancel_call)
    mark_children = AsyncMock()
    monkeypatch.setattr(cancellation, "_safe_mark_children_cancelled", mark_children)
    monkeypatch.setattr(cancellation, "wait_for_call_inactive", AsyncMock(return_value=True))

    cancelled = await cancellation.cancel_active_runs_for_conversation(
        CONVERSATION_ID,
        tenant="syncly",
        user_id=USER_ID,
        origin_type="goal_progress",
        settle_timeout_seconds=0,
    )

    assert cancelled == [goal_root_call_id]
    cancel_call.assert_awaited_once_with(goal_root_call_id, tenant="syncly", user_id=USER_ID)
    mark_children.assert_awaited_once_with(CONVERSATION_ID, goal_root_call_id, tenant="syncly", user_id=USER_ID)


async def test_check_now_enqueues_waiting_goal_reassessment(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_endpoint(monkeypatch)
    snapshot = _snapshot()
    enqueue = AsyncMock(return_value=f"goal_check_now_{GOAL_ID}_3")
    overview = SimpleNamespace(goal=SimpleNamespace(status="waiting"))
    monkeypatch.setattr(conversations.GoalService, "get_latest_conversation_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(conversations, "enqueue_goal_check_now", enqueue)
    monkeypatch.setattr(conversations, "_goal_overview_for_snapshot", AsyncMock(return_value=overview))

    result = await conversations.check_conversation_goal_now(
        conversation_id=CONVERSATION_ID,
        current_user=_user(),
    )

    assert result is overview
    enqueue.assert_awaited_once_with(snapshot=snapshot, user_id=_user().user_id)


async def test_check_now_rejects_paused_goal(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_endpoint(monkeypatch)
    monkeypatch.setattr(
        conversations.GoalService,
        "get_latest_conversation_goal",
        AsyncMock(return_value=_snapshot("paused")),
    )
    enqueue = AsyncMock()
    monkeypatch.setattr(conversations, "enqueue_goal_check_now", enqueue)

    with pytest.raises(HTTPException) as exc_info:
        await conversations.check_conversation_goal_now(
            conversation_id=CONVERSATION_ID,
            current_user=_user(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "Resume the goal first."
    enqueue.assert_not_awaited()


async def test_check_now_rejects_blocked_goal(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_endpoint(monkeypatch)
    monkeypatch.setattr(
        conversations.GoalService,
        "get_latest_conversation_goal",
        AsyncMock(return_value=_snapshot("blocked")),
    )
    enqueue = AsyncMock()
    monkeypatch.setattr(conversations, "enqueue_goal_check_now", enqueue)

    with pytest.raises(HTTPException) as exc_info:
        await conversations.check_conversation_goal_now(
            conversation_id=CONVERSATION_ID,
            current_user=_user(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "Reply in chat to unblock this goal."
    enqueue.assert_not_awaited()


async def test_check_now_rejects_hidden_run_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_endpoint(monkeypatch)
    snapshot = _snapshot()
    active_run = SimpleNamespace(
        id=RealTestDataFactory.create_unique_id("run"),
        root_call_id=RealTestDataFactory.create_unique_id("root-call"),
    )
    monkeypatch.setattr(conversations.GoalService, "get_latest_conversation_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(
        conversations,
        "enqueue_goal_check_now",
        AsyncMock(
            side_effect=GoalBackgroundRunInFlightError(
                conversation_id=CONVERSATION_ID,
                active_run=active_run,
            )
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        await conversations.check_conversation_goal_now(
            conversation_id=CONVERSATION_ID,
            current_user=_user(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "The agent is already working on this goal."


async def test_check_now_rejects_duplicate_job(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_endpoint(monkeypatch)
    snapshot = _snapshot()
    monkeypatch.setattr(conversations.GoalService, "get_latest_conversation_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(
        conversations,
        "enqueue_goal_check_now",
        AsyncMock(
            side_effect=conversations.GoalCheckNowAlreadyQueuedError(
                "A re-check is already queued or running for this goal."
            )
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        await conversations.check_conversation_goal_now(
            conversation_id=CONVERSATION_ID,
            current_user=_user(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "A re-check is already queued or running for this goal."


@pytest.mark.parametrize("action", ["cancel", "check-now"])
async def test_goal_control_requires_editor_access(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    monkeypatch.setattr(conversations, "require_goal_feature_enabled", lambda _tenant: None)
    monkeypatch.setattr(
        conversations,
        "require_conversation_access",
        AsyncMock(side_effect=HTTPException(status_code=403, detail="Editor access required.")),
    )

    with pytest.raises(HTTPException) as exc_info:
        if action == "cancel":
            await conversations.cancel_conversation_goal(
                None,
                conversation_id=CONVERSATION_ID,
                current_user=_user(),
            )
        else:
            await conversations.check_conversation_goal_now(
                conversation_id=CONVERSATION_ID,
                current_user=_user(),
            )

    assert exc_info.value.status_code == 403


@pytest.mark.parametrize("action", ["cancel", "check-now"])
async def test_goal_control_requires_enabled_feature(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    def _disabled(_tenant: str | None) -> None:
        raise GoalFeatureDisabledError("Goals are not enabled for this tenant.")

    monkeypatch.setattr(conversations, "require_goal_feature_enabled", _disabled)
    access = AsyncMock()
    monkeypatch.setattr(conversations, "require_conversation_access", access)

    with pytest.raises(HTTPException) as exc_info:
        if action == "cancel":
            await conversations.cancel_conversation_goal(
                None,
                conversation_id=CONVERSATION_ID,
                current_user=_user(),
            )
        else:
            await conversations.check_conversation_goal_now(
                conversation_id=CONVERSATION_ID,
                current_user=_user(),
            )

    assert exc_info.value.status_code == 403
    access.assert_not_awaited()
