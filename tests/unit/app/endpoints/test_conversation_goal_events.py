from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from agentflow_core.app.endpoints import conversation_goals, conversation_views, conversations
from agentflow_core.app.endpoints.conversation_principal import resolve_conversation_principal
from agentflow_core.goals.feature_policy import GoalFeatureDisabledError
from agentflow_core.goals.models import GoalEventData, GoalRunData, GoalSnapshot
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _now() -> datetime:
    return datetime(2026, 7, 27, 12, 0, 0)


def _viewer() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|viewer"),
        email="viewer@example.com",
        tenant_name="contoso",
    )


def _snapshot() -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Complete the rollout",
            status="in_progress",
            version=60,
            created_at=_now(),
            updated_at=_now(),
        )
    )


def _event(sequence: int) -> GoalEventData:
    return GoalEventData(
        id=f"gevt_{sequence}",
        goal_id="goal_1",
        conversation_id="conv_1",
        sequence=sequence,
        event_type="checkpointed",
        actor_type="agent",
        actor_id=f"call_{sequence}",
        from_status="in_progress",
        to_status="in_progress",
        from_version=sequence,
        to_version=sequence + 1,
        payload={"outcome": "continue", "summary": f"Checkpoint {sequence}"},
        created_at=_now() + timedelta(minutes=sequence),
    )


@pytest.fixture
def goal_events_client() -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(conversations.router, prefix="/api/v1")
    app.dependency_overrides[conversations.get_conversation_principal] = _viewer
    app.dependency_overrides[resolve_conversation_principal] = _viewer
    with TestClient(app) as test_client:
        yield test_client


def _enable_goal_events(monkeypatch: pytest.MonkeyPatch, events: list[GoalEventData]) -> AsyncMock:
    require_access = AsyncMock(return_value=None)

    async def _list_recent_events(
        goal_id: str,
        *,
        before_sequence: int | None = None,
        limit: int = 20,
    ) -> list[GoalEventData]:
        assert goal_id == "goal_1"
        eligible = [event for event in events if before_sequence is None or event.sequence < before_sequence]
        return eligible[-limit:]

    async def _get_next_status_event(
        goal_id: str,
        *,
        after_sequence: int,
    ) -> GoalEventData | None:
        assert goal_id == "goal_1"
        return next(
            (event for event in events if event.sequence > after_sequence and event.to_status is not None),
            None,
        )

    monkeypatch.setattr(conversation_goals, "require_goal_feature_enabled", lambda _tenant_name: None)
    monkeypatch.setattr(conversation_views.database_clock, "now_naive", AsyncMock(return_value=_now()))
    monkeypatch.setattr(
        conversation_views.database_clock, "utc_now", AsyncMock(return_value=_now().replace(tzinfo=timezone.utc))
    )
    monkeypatch.setattr(conversation_goals, "require_conversation_access", require_access)
    monkeypatch.setattr(
        conversations.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(id="conv_1")),
    )
    monkeypatch.setattr(
        conversations.ConversationService,
        "get_marker",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        conversation_goals.GoalService,
        "get_latest_conversation_goal",
        AsyncMock(return_value=_snapshot()),
    )
    monkeypatch.setattr(conversation_goals.GoalService, "list_recent_events", _list_recent_events)
    monkeypatch.setattr(conversation_goals.GoalService, "get_next_status_event", _get_next_status_event)
    monkeypatch.setattr(
        conversation_goals.GoalService,
        "list_continuations",
        AsyncMock(return_value=[]),
    )
    return require_access


def test_goal_events_pages_newest_first_and_overview_reports_total(
    goal_events_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = [_event(sequence) for sequence in range(1, 61)]
    require_access = _enable_goal_events(monkeypatch, events)

    first_page = goal_events_client.get("/api/v1/conversations/conv_1/goal/events")
    second_page = goal_events_client.get(
        "/api/v1/conversations/conv_1/goal/events",
        params={"before_sequence": 11},
    )
    overview = goal_events_client.get("/api/v1/conversations/conv_1/goal")

    assert first_page.status_code == 200
    assert [event["sequence"] for event in first_page.json()["events"]] == list(range(60, 10, -1))
    assert first_page.json()["has_more"] is True
    assert first_page.json()["events"][0]["actor_type"] == "agent"
    assert first_page.json()["events"][0]["actor_id"] == "call_60"
    assert second_page.status_code == 200
    assert [event["sequence"] for event in second_page.json()["events"]] == list(range(10, 0, -1))
    assert second_page.json()["has_more"] is False
    assert overview.status_code == 200
    assert overview.json()["timeline_total"] == 60
    assert require_access.await_args_list == [
        call("conv_1", _viewer().user_id),
        call("conv_1", _viewer().user_id),
        call("conv_1", _viewer().user_id),
    ]


def test_goal_events_rejects_limit_above_100(
    goal_events_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_goal_events(monkeypatch, [])

    response = goal_events_client.get(
        "/api/v1/conversations/conv_1/goal/events",
        params={"limit": 200},
    )

    assert response.status_code == 422


def test_goal_events_rejects_cursor_above_database_range(
    goal_events_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_goal_events(monkeypatch, [])

    response = goal_events_client.get(
        "/api/v1/conversations/conv_1/goal/events",
        params={"before_sequence": 9_223_372_036_854_775_808},
    )

    assert response.status_code == 422


def test_goal_events_returns_404_when_conversation_has_no_goal(
    goal_events_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_goal_events(monkeypatch, [])
    monkeypatch.setattr(
        conversation_goals.GoalService,
        "get_latest_conversation_goal",
        AsyncMock(return_value=None),
    )

    response = goal_events_client.get("/api/v1/conversations/conv_1/goal/events")

    assert response.status_code == 404
    assert response.json()["detail"] == "Conversation conv_1 has no goal"


def test_goal_events_returns_403_when_feature_is_disabled(
    goal_events_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_access = _enable_goal_events(monkeypatch, [])

    def _disabled(_tenant_name: str | None) -> None:
        raise GoalFeatureDisabledError("Goals are not enabled for this tenant.")

    monkeypatch.setattr(conversation_goals, "require_goal_feature_enabled", _disabled)

    response = goal_events_client.get("/api/v1/conversations/conv_1/goal/events")

    assert response.status_code == 403
    require_access.assert_not_awaited()


def test_goal_events_resolve_waits_across_page_boundaries(
    goal_events_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wait_event = GoalEventData(
        id="gevt_49",
        goal_id="goal_1",
        conversation_id="conv_1",
        sequence=49,
        event_type="checkpointed",
        actor_type="agent",
        actor_id="call_49",
        from_status="in_progress",
        to_status="waiting",
        from_version=49,
        to_version=50,
        payload={"outcome": "wait", "status_message": "Waiting"},
        created_at=_now() + timedelta(minutes=49),
    )
    non_status_event = GoalEventData(
        id="gevt_50",
        goal_id="goal_1",
        conversation_id="conv_1",
        sequence=50,
        event_type="continuation_started",
        actor_type="agent",
        actor_id="call_50",
        from_version=50,
        to_version=50,
        created_at=_now() + timedelta(minutes=50),
    )
    resolver_event = GoalEventData(
        id="gevt_51",
        goal_id="goal_1",
        conversation_id="conv_1",
        sequence=51,
        event_type="checkpointed",
        actor_type="agent",
        actor_id="call_51",
        from_status="waiting",
        to_status="in_progress",
        from_version=50,
        to_version=51,
        payload={"outcome": "continue"},
        created_at=_now() + timedelta(minutes=51),
    )
    _enable_goal_events(monkeypatch, [wait_event, non_status_event, resolver_event])

    response = goal_events_client.get(
        "/api/v1/conversations/conv_1/goal/events",
        params={"before_sequence": 51},
    )

    assert response.status_code == 200
    serialized_wait = next(event for event in response.json()["events"] if event["sequence"] == 49)
    assert serialized_wait["resolved_by_event_id"] == "gevt_51"
    assert serialized_wait["resolved_at"] == resolver_event.created_at.replace(tzinfo=timezone.utc).isoformat()
