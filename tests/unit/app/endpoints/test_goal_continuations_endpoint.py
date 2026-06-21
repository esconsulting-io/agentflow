from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.endpoints import goal_continuations
from app.endpoints.principal_guards import MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE
from app.middleware.auth0_middleware import Auth0User
from app.schemas.goals import GoalContinuationCallbackRequest
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.services.goal_continuation_runner import GoalContinuationFollowUpError
from framework.services.goal_service import GoalContinuationRequestRecord, GoalNotFoundError

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 18, 12, 0, 0)


def _machine(scopes: list[str]) -> Auth0User:
    return Auth0User(
        auth0_user_id="svc|workflow",
        tenant_name="syncly",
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
    record_continuation_request = AsyncMock(return_value=callback_record)
    run_goal_continuation_follow_up = AsyncMock(return_value=_snapshot(status="in_progress"))

    monkeypatch.setattr(
        goal_continuations.GoalService,
        "record_continuation_request",
        record_continuation_request,
    )
    monkeypatch.setattr(goal_continuations.GoalService, "list_recent_events", AsyncMock(return_value=[]))
    monkeypatch.setattr(goal_continuations.GoalService, "list_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(goal_continuations.ConversationService, "get_marker", AsyncMock(return_value=None))
    monkeypatch.setattr(goal_continuations, "run_goal_continuation_follow_up", run_goal_continuation_follow_up)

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

    record_continuation_request.assert_awaited_once()
    continuation_id, payload = record_continuation_request.await_args.args
    assert continuation_id == "gcont_1"
    assert payload.actor_type == "workflow"
    assert payload.actor_id == "journey_1"
    assert payload.idempotency_key == "reply_1"
    run_goal_continuation_follow_up.assert_awaited_once_with(callback_record)
    assert response.conversation_id == "conv_1"
    assert response.goal.id == "goal_1"
    assert response.goal.status == "in_progress"


async def test_request_goal_continuation_does_not_follow_up_ignored_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_continuation_request = AsyncMock(return_value=_callback_record(event_type="continuation_ignored"))
    run_goal_continuation_follow_up = AsyncMock()
    monkeypatch.setattr(
        goal_continuations.GoalService,
        "record_continuation_request",
        record_continuation_request,
    )
    monkeypatch.setattr(goal_continuations.GoalService, "list_recent_events", AsyncMock(return_value=[]))
    monkeypatch.setattr(goal_continuations.GoalService, "list_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(goal_continuations.ConversationService, "get_marker", AsyncMock(return_value=None))
    monkeypatch.setattr(goal_continuations, "run_goal_continuation_follow_up", run_goal_continuation_follow_up)

    response = await goal_continuations.request_goal_continuation(
        GoalContinuationCallbackRequest(idempotency_key="reply_1"),
        continuation_id="gcont_1",
        current_principal=_machine([MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE]),
    )

    assert response.goal.id == "goal_1"
    run_goal_continuation_follow_up.assert_not_awaited()


async def test_request_goal_continuation_runs_duplicate_callback_for_seed_idempotency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback_record = _callback_record(duplicate=True)
    record_continuation_request = AsyncMock(return_value=callback_record)
    run_goal_continuation_follow_up = AsyncMock(return_value=None)

    monkeypatch.setattr(
        goal_continuations.GoalService,
        "record_continuation_request",
        record_continuation_request,
    )
    monkeypatch.setattr(goal_continuations.GoalService, "list_recent_events", AsyncMock(return_value=[]))
    monkeypatch.setattr(goal_continuations.GoalService, "list_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(goal_continuations.ConversationService, "get_marker", AsyncMock(return_value=None))
    monkeypatch.setattr(goal_continuations, "run_goal_continuation_follow_up", run_goal_continuation_follow_up)

    response = await goal_continuations.request_goal_continuation(
        GoalContinuationCallbackRequest(idempotency_key="reply_1"),
        continuation_id="gcont_1",
        current_principal=_machine([MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE]),
    )

    assert response.goal.id == "goal_1"
    run_goal_continuation_follow_up.assert_awaited_once_with(callback_record)


async def test_request_goal_continuation_returns_503_when_follow_up_is_not_durably_handled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback_record = _callback_record()
    run_goal_continuation_follow_up = AsyncMock(side_effect=GoalContinuationFollowUpError("not handled"))
    monkeypatch.setattr(
        goal_continuations.GoalService,
        "record_continuation_request",
        AsyncMock(return_value=callback_record),
    )
    monkeypatch.setattr(goal_continuations, "run_goal_continuation_follow_up", run_goal_continuation_follow_up)

    with pytest.raises(HTTPException) as exc_info:
        await goal_continuations.request_goal_continuation(
            GoalContinuationCallbackRequest(idempotency_key="reply_1"),
            continuation_id="gcont_1",
            current_principal=_machine([MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE]),
        )

    assert exc_info.value.status_code == 503
    run_goal_continuation_follow_up.assert_awaited_once_with(callback_record)


async def test_request_goal_continuation_requires_machine_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    record_continuation_request = AsyncMock()
    monkeypatch.setattr(
        goal_continuations.GoalService,
        "record_continuation_request",
        record_continuation_request,
    )

    with pytest.raises(HTTPException) as exc_info:
        await goal_continuations.request_goal_continuation(
            GoalContinuationCallbackRequest(idempotency_key="reply_1"),
            continuation_id="gcont_1",
            current_principal=_machine([]),
        )

    assert exc_info.value.status_code == 403
    record_continuation_request.assert_not_awaited()


async def test_request_goal_continuation_returns_404_for_missing_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        goal_continuations.GoalService,
        "record_continuation_request",
        AsyncMock(side_effect=GoalNotFoundError("Goal continuation 'gcont_1' not found")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await goal_continuations.request_goal_continuation(
            GoalContinuationCallbackRequest(idempotency_key="reply_1"),
            continuation_id="gcont_1",
            current_principal=_machine([MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE]),
        )

    assert exc_info.value.status_code == 404
