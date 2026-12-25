from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException, Request
import pytest

from agentflow_core.agents.goal_background_run_guard import GoalBackgroundRunInFlightError
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints import cancellation, conversation_goals, conversation_views, conversations
from agentflow_core.app.schemas.goals import GoalActionRequest
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.goals.feature_policy import GoalFeatureDisabledError
from agentflow_core.goals.models import GoalRunData, GoalSnapshot
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory

CONVERSATION_ID = RealTestDataFactory.create_unique_id("goal-control-conversation")
GOAL_ID = RealTestDataFactory.create_unique_id("goal-control")
USER_ID = canonical_test_user_id(f"auth0|{RealTestDataFactory.create_unique_id('goal-controller')}")


def _database_without_child_parts() -> SimpleNamespace:
    """A conversation database whose cancelled root has no child execution parts left to cancel."""
    return SimpleNamespace(get_conversation_parts=AsyncMock(return_value=[]))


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
    monkeypatch.setattr(cancellation, "ConversationPartReadStore", lambda db: db)
    monkeypatch.setattr(cancellation, "get_database", AsyncMock(return_value=_database_without_child_parts()))
    monkeypatch.setattr(cancellation, "wait_for_call_inactive", AsyncMock(return_value=False))
    with pytest.raises(HTTPException) as error:
        await cancellation.cancel_active_runs_for_conversation(
            CONVERSATION_ID,
            tenant="contoso",
            user_id=USER_ID,
            require_settled=True,
        )
    assert error.value.status_code == 409
    assert "cancellation" in error.value.detail.lower()


def _user() -> AuthenticatedPrincipal:
    principal = authenticated_principal_fixture(
        user_id=USER_ID,
        tenant_name="contoso",
    )
    return principal.model_copy(update={"runtime_budget_context": tenant_budget_context("contoso")})


def _http_request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": []})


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
    monkeypatch.setattr(conversation_goals, "require_goal_feature_enabled", lambda _tenant: None)
    monkeypatch.setattr(conversation_views, "require_conversation_access", AsyncMock(return_value=None))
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
    monkeypatch.setattr(conversation_goals.GoalService, "cancel_conversation_goal", cancel)
    monkeypatch.setattr(conversation_goals, "goal_overview_for_snapshot", AsyncMock(return_value=overview))
    cancel_runs = AsyncMock(return_value=[])
    monkeypatch.setattr(conversation_goals, "cancel_active_runs_for_conversation", cancel_runs)

    result = await conversation_goals.cancel_conversation_goal(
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
        tenant="contoso",
        user_id=_user().user_id,
        origin_type="goal_progress",
    )


async def test_goal_cancel_targets_only_hidden_goal_progress_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    goal_root_call_id = RealTestDataFactory.create_unique_id("goal-root")
    list_runs = AsyncMock(
        return_value=[SimpleNamespace(root_call_id=goal_root_call_id, metadata={"origin_type": "goal_progress"})]
    )
    monkeypatch.setattr(cancellation.ConversationService, "list_runs", list_runs)
    cancel_call = AsyncMock(return_value=True)
    monkeypatch.setattr(cancellation, "cancel_call", cancel_call)
    database = _database_without_child_parts()
    monkeypatch.setattr(cancellation, "ConversationPartReadStore", lambda db: db)
    monkeypatch.setattr(cancellation, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(cancellation, "wait_for_call_inactive", AsyncMock(return_value=True))

    cancelled = await cancellation.cancel_active_runs_for_conversation(
        CONVERSATION_ID,
        tenant="contoso",
        user_id=USER_ID,
        origin_type="goal_progress",
        settle_timeout_seconds=0,
    )

    assert cancelled == [goal_root_call_id]
    list_runs.assert_awaited_once_with(
        CONVERSATION_ID,
        statuses=cancellation.CONVERSATION_RUN_OPEN_STATUSES,
        include_runs_with_active_children=False,
        origin_type="goal_progress",
        limit=None,
    )
    cancel_call.assert_awaited_once_with(goal_root_call_id, tenant="contoso", user_id=USER_ID)
    # The cancelled root's child execution parts are looked up so they can be cancelled too.
    database.get_conversation_parts.assert_awaited_once_with(
        CONVERSATION_ID, root_call_id=goal_root_call_id, include_replaced=True
    )


async def test_check_now_enqueues_waiting_goal_reassessment(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_endpoint(monkeypatch)
    snapshot = _snapshot()
    enqueue = AsyncMock(return_value=f"goal_check_now_{GOAL_ID}_3")
    overview = SimpleNamespace(goal=SimpleNamespace(status="waiting"))
    monkeypatch.setattr(
        conversation_goals.GoalService, "get_latest_conversation_goal", AsyncMock(return_value=snapshot)
    )
    monkeypatch.setattr(conversation_goals, "enqueue_goal_check_now", enqueue)
    monkeypatch.setattr(conversation_goals, "goal_overview_for_snapshot", AsyncMock(return_value=overview))

    result = await conversation_goals.check_conversation_goal_now(
        _http_request(),
        conversation_id=CONVERSATION_ID,
        current_user=_user(),
    )

    assert result is overview
    enqueue.assert_awaited_once_with(
        snapshot=snapshot,
        user_id=_user().user_id,
        model_policy_overlay=None,
        budget_context=tenant_budget_context("contoso"),
    )


async def test_check_now_fails_closed_without_budget_context(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_endpoint(monkeypatch)
    monkeypatch.setattr(
        conversation_goals.GoalService, "get_latest_conversation_goal", AsyncMock(return_value=_snapshot())
    )
    enqueue = AsyncMock()
    monkeypatch.setattr(conversation_goals, "enqueue_goal_check_now", enqueue)

    with pytest.raises(HTTPException) as error:
        await conversation_goals.check_conversation_goal_now(
            _http_request(),
            conversation_id=CONVERSATION_ID,
            current_user=_user().model_copy(update={"runtime_budget_context": None}),
        )

    assert error.value.status_code == 503
    assert error.value.detail == "Goal budget context is unavailable."
    enqueue.assert_not_awaited()


async def test_check_now_rejects_paused_goal(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_endpoint(monkeypatch)
    monkeypatch.setattr(
        conversation_goals.GoalService,
        "get_latest_conversation_goal",
        AsyncMock(return_value=_snapshot("paused")),
    )
    enqueue = AsyncMock()
    monkeypatch.setattr(conversation_goals, "enqueue_goal_check_now", enqueue)

    with pytest.raises(ApiError) as exc_info:
        await conversation_goals.check_conversation_goal_now(
            _http_request(),
            conversation_id=CONVERSATION_ID,
            current_user=_user(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "goal_paused"
    assert exc_info.value.detail == "Resume the goal first."
    enqueue.assert_not_awaited()


async def test_check_now_rejects_blocked_goal(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_endpoint(monkeypatch)
    monkeypatch.setattr(
        conversation_goals.GoalService,
        "get_latest_conversation_goal",
        AsyncMock(return_value=_snapshot("blocked")),
    )
    enqueue = AsyncMock()
    monkeypatch.setattr(conversation_goals, "enqueue_goal_check_now", enqueue)

    with pytest.raises(ApiError) as exc_info:
        await conversation_goals.check_conversation_goal_now(
            _http_request(),
            conversation_id=CONVERSATION_ID,
            current_user=_user(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "goal_blocked"
    assert exc_info.value.detail == "Reply in chat to unblock this goal."
    enqueue.assert_not_awaited()


async def test_check_now_rejects_hidden_run_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_endpoint(monkeypatch)
    snapshot = _snapshot()
    active_run = SimpleNamespace(
        id=RealTestDataFactory.create_unique_id("run"),
        root_call_id=RealTestDataFactory.create_unique_id("root-call"),
    )
    monkeypatch.setattr(
        conversation_goals.GoalService, "get_latest_conversation_goal", AsyncMock(return_value=snapshot)
    )
    monkeypatch.setattr(
        conversation_goals,
        "enqueue_goal_check_now",
        AsyncMock(
            side_effect=GoalBackgroundRunInFlightError(
                conversation_id=CONVERSATION_ID,
                active_run=active_run,
            )
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        await conversation_goals.check_conversation_goal_now(
            _http_request(),
            conversation_id=CONVERSATION_ID,
            current_user=_user(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "The agent is already working on this goal."


async def test_check_now_rejects_duplicate_job(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_endpoint(monkeypatch)
    snapshot = _snapshot()
    monkeypatch.setattr(
        conversation_goals.GoalService, "get_latest_conversation_goal", AsyncMock(return_value=snapshot)
    )
    monkeypatch.setattr(
        conversation_goals,
        "enqueue_goal_check_now",
        AsyncMock(
            side_effect=conversation_goals.GoalCheckNowAlreadyQueuedError(
                "A re-check is already queued or running for this goal."
            )
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        await conversation_goals.check_conversation_goal_now(
            _http_request(),
            conversation_id=CONVERSATION_ID,
            current_user=_user(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "A re-check is already queued or running for this goal."


@pytest.mark.parametrize("action", ["cancel", "check-now"])
async def test_goal_control_requires_editor_access(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    monkeypatch.setattr(conversation_goals, "require_goal_feature_enabled", lambda _tenant: None)
    monkeypatch.setattr(
        conversation_views,
        "require_conversation_access",
        AsyncMock(side_effect=HTTPException(status_code=403, detail="Editor access required.")),
    )

    with pytest.raises(HTTPException) as exc_info:
        if action == "cancel":
            await conversation_goals.cancel_conversation_goal(
                None,
                conversation_id=CONVERSATION_ID,
                current_user=_user(),
            )
        else:
            await conversation_goals.check_conversation_goal_now(
                _http_request(),
                conversation_id=CONVERSATION_ID,
                current_user=_user(),
            )

    assert exc_info.value.status_code == 403


@pytest.mark.parametrize("action", ["cancel", "check-now"])
async def test_goal_control_requires_enabled_feature(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    def _disabled(_tenant: str | None) -> None:
        raise GoalFeatureDisabledError("Goals are not enabled for this tenant.")

    monkeypatch.setattr(conversation_goals, "require_goal_feature_enabled", _disabled)
    access = AsyncMock()
    monkeypatch.setattr(conversation_views, "require_conversation_access", access)

    with pytest.raises(HTTPException) as exc_info:
        if action == "cancel":
            await conversation_goals.cancel_conversation_goal(
                None,
                conversation_id=CONVERSATION_ID,
                current_user=_user(),
            )
        else:
            await conversation_goals.check_conversation_goal_now(
                _http_request(),
                conversation_id=CONVERSATION_ID,
                current_user=_user(),
            )

    assert exc_info.value.status_code == 403
    access.assert_not_awaited()
