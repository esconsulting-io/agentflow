from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
from fastapi.routing import APIRoute
import pytest

from agentflow_core.agents.goal_wake import WakeResult
from agentflow_core.app.authorization import declared_policies
from agentflow_core.app.endpoints import goal_continuations
from agentflow_core.app.endpoints.principal_guards import MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE
from agentflow_core.app.schemas.goals import GoalContinuationCallbackRequest
from agentflow_core.database import clock as database_clock
from agentflow_core.goals.errors import GoalContinuationFollowUpEnqueueError, GoalNotFoundError
from agentflow_core.goals.models import GoalEventData, GoalRunData, GoalSnapshot
from agentflow_core.goals.service_support import GoalContinuationRequestRecord
from agentflow_core.goals.wake_types import WakeReason
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


@pytest.fixture(autouse=True)
def _continuation_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(database_clock, "now_naive", AsyncMock(return_value=_now()))
    monkeypatch.setattr(database_clock, "utc_now", AsyncMock(return_value=_now().replace(tzinfo=timezone.utc)))
    monkeypatch.setattr(
        goal_continuations.GoalService,
        "get_continuation",
        AsyncMock(return_value=SimpleNamespace(goal_id="goal_1")),
    )


def _now() -> datetime:
    return datetime(2026, 6, 18, 12, 0, 0)


def _machine(scopes: list[str]) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("svc|workflow"),
        tenant_name="tenant_a",
        principal_type="machine",
        token_scopes=scopes,
    )


def _snapshot(status: str = "waiting") -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Book the meeting",
            status=status,
            version=2,
            created_at=_now(),
            updated_at=_now(),
        )
    )


def _event() -> GoalEventData:
    return GoalEventData(
        id="gevt_2",
        goal_id="goal_1",
        conversation_id="conv_1",
        sequence=2,
        event_type="continuation_requested",
        actor_type="workflow",
        actor_id="journey_1",
        created_at=_now(),
    )


def _callback_record(
    event_type: str = "continuation_requested",
    *,
    duplicate: bool = False,
) -> GoalContinuationRequestRecord:
    return GoalContinuationRequestRecord(
        snapshot=_snapshot(),
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        event_type=event_type,
        actor_type="workflow",
        summary="Reply webhook received",
        source_event_id="reply_1",
        actor_id="journey_1",
        continuation_status="active",
        duplicate=duplicate,
    )


async def test_request_goal_continuation_records_callback_and_returns_overview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback_record = _callback_record()
    wake = AsyncMock(return_value=WakeResult(snapshot=callback_record.snapshot, record=callback_record))
    monkeypatch.setattr(goal_continuations, "wake_goal", wake)
    monkeypatch.setattr(goal_continuations.GoalService, "list_recent_events", AsyncMock(return_value=[_event()]))
    monkeypatch.setattr(goal_continuations.GoalService, "list_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(goal_continuations.ConversationService, "get_marker", AsyncMock(return_value=None))

    response = await goal_continuations.request_goal_continuation(
        GoalContinuationCallbackRequest(
            actor_id="journey_1",
            summary="Reply webhook received",
            source_event_id="reply_1",
            idempotency_key="reply_1",
        ),
        continuation_id="gcont_1",
        current_principal=_machine([MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE]),
    )

    wake.assert_awaited_once_with(
        "goal_1",
        reason=WakeReason.EVENT_FIRED,
        payload={
            "actor_id": "journey_1",
            "summary": "Reply webhook received",
            "source_event_id": "reply_1",
            "idempotency_key": "reply_1",
        },
        continuation_id="gcont_1",
    )
    assert response.timeline_total == 2
    assert response.conversation_id == "conv_1"
    assert response.goal.id == "goal_1"
    assert response.goal.status == "waiting"


async def test_request_goal_continuation_does_not_follow_up_ignored_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback_record = _callback_record(event_type="continuation_ignored")
    wake = AsyncMock(return_value=WakeResult(snapshot=callback_record.snapshot, record=callback_record))
    monkeypatch.setattr(goal_continuations, "wake_goal", wake)
    monkeypatch.setattr(goal_continuations.GoalService, "list_recent_events", AsyncMock(return_value=[_event()]))
    monkeypatch.setattr(goal_continuations.GoalService, "list_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(goal_continuations.ConversationService, "get_marker", AsyncMock(return_value=None))

    response = await goal_continuations.request_goal_continuation(
        GoalContinuationCallbackRequest(idempotency_key="reply_1"),
        continuation_id="gcont_1",
        current_principal=_machine([MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE]),
    )

    assert response.goal.id == "goal_1"
    wake.assert_awaited_once()


async def test_request_goal_continuation_runs_duplicate_callback_for_seed_idempotency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback_record = _callback_record(duplicate=True)
    wake = AsyncMock(return_value=WakeResult(snapshot=callback_record.snapshot, record=callback_record))
    monkeypatch.setattr(goal_continuations, "wake_goal", wake)
    monkeypatch.setattr(goal_continuations.GoalService, "list_recent_events", AsyncMock(return_value=[_event()]))
    monkeypatch.setattr(goal_continuations.GoalService, "list_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(goal_continuations.ConversationService, "get_marker", AsyncMock(return_value=None))

    response = await goal_continuations.request_goal_continuation(
        GoalContinuationCallbackRequest(idempotency_key="reply_1"),
        continuation_id="gcont_1",
        current_principal=_machine([MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE]),
    )

    assert response.goal.id == "goal_1"
    wake.assert_awaited_once()


async def test_request_goal_continuation_returns_503_when_follow_up_cannot_be_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = Mock()
    monkeypatch.setattr(
        goal_continuations,
        "wake_goal",
        AsyncMock(side_effect=GoalContinuationFollowUpEnqueueError("not queued")),
    )
    monkeypatch.setattr(goal_continuations, "logger", logger)

    with pytest.raises(HTTPException) as exc_info:
        await goal_continuations.request_goal_continuation(
            GoalContinuationCallbackRequest(idempotency_key="reply_1"),
            continuation_id="gcont_1",
            current_principal=_machine([MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE]),
        )

    assert exc_info.value.status_code == 503
    logger.error.assert_called_once_with(
        "Goal continuation callback could not be queued",
        event="goal_continuation_callback_queue_failed",
        data={
            "continuation_id": "gcont_1",
            "idempotency_key": "reply_1",
            "source_event_id": None,
        },
        exc_info=True,
    )


def _request_route_policy():
    route = next(
        route
        for route in goal_continuations.router.routes
        if isinstance(route, APIRoute) and route.path.endswith("/{continuation_id}/request")
    )
    (policy,) = declared_policies(route.dependant)
    return policy


def test_request_goal_continuation_requires_machine_scope() -> None:
    # The route's machine_scope policy refuses the caller before the handler runs (SEC-2).
    policy = _request_route_policy()

    assert policy.id == f"machine_scope:{MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE}"
    assert not policy.check(_machine([]))
    assert policy.check(_machine([MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE]))


async def test_request_goal_continuation_allows_local_dev_bypass_principal(
    dev_auth_bypass, monkeypatch: pytest.MonkeyPatch
) -> None:
    callback_record = _callback_record()
    wake = AsyncMock(return_value=WakeResult(snapshot=callback_record.snapshot, record=callback_record))
    monkeypatch.setattr(goal_continuations, "wake_goal", wake)
    monkeypatch.setattr(goal_continuations.GoalService, "list_recent_events", AsyncMock(return_value=[_event()]))
    monkeypatch.setattr(goal_continuations.GoalService, "list_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(goal_continuations.ConversationService, "get_marker", AsyncMock(return_value=None))

    response = await goal_continuations.request_goal_continuation(
        GoalContinuationCallbackRequest(idempotency_key="reply_1"),
        continuation_id="gcont_1",
        current_principal=authenticated_principal_fixture(
            user_id=canonical_test_user_id("dev|local-dev-user"),
            tenant_name="tenant_a",
            principal_type="user",
        ),
    )

    assert response.goal.id == "goal_1"
    wake.assert_awaited_once()
    assert _request_route_policy().check(
        authenticated_principal_fixture(
            user_id=canonical_test_user_id("dev|local-dev-user"),
            tenant_name="tenant_a",
            principal_type="user",
        )
    )


async def test_request_goal_continuation_returns_404_for_missing_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        goal_continuations.GoalService,
        "get_continuation",
        AsyncMock(side_effect=GoalNotFoundError("Goal continuation 'gcont_1' not found")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await goal_continuations.request_goal_continuation(
            GoalContinuationCallbackRequest(idempotency_key="reply_1"),
            continuation_id="gcont_1",
            current_principal=_machine([MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE]),
        )

    assert exc_info.value.status_code == 404
