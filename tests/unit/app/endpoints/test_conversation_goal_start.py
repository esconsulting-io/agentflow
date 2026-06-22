from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints import conversations
from app.middleware.auth0_middleware import Auth0User
from app.schemas.goals import GoalStartRequest
from framework.goals.models import GoalCriterionData, GoalRunData, GoalSnapshot

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 22, 12, 0, 0)


def _user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_test",
        email="test@syncly.com",
        tenant_name="syncly",
    )


def _snapshot() -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Book a meeting with Contact A",
            status="in_progress",
            version=1,
            created_at=_now(),
            updated_at=_now(),
        ),
        criteria=[
            GoalCriterionData(
                id="gcrit_2",
                goal_id="goal_1",
                title="Send a calendar invite",
                status="pending",
                ordinal=1,
                created_at=_now(),
                updated_at=_now(),
            ),
            GoalCriterionData(
                id="gcrit_1",
                goal_id="goal_1",
                title="Confirm availability",
                status="pending",
                ordinal=0,
                created_at=_now(),
                updated_at=_now(),
            ),
        ],
    )


async def test_start_conversation_goal_schedules_title_from_goal_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = _snapshot()
    scheduled: list[str] = []
    tasks: list[asyncio.Task[object]] = []
    title_requests: list[tuple[str, str]] = []
    follow_up_calls: list[dict[str, object]] = []

    def _fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled.append(description)
        tasks.append(asyncio.create_task(coro))

    async def _generate_title_background(conversation_id: str, seed_message: str) -> None:
        title_requests.append((conversation_id, seed_message))

    async def _run_goal_start_follow_up(snapshot_arg: GoalSnapshot, **kwargs: object) -> None:
        follow_up_calls.append({"snapshot": snapshot_arg, **kwargs})

    monkeypatch.setattr(conversations, "require_conversation_access", AsyncMock(return_value=None))
    monkeypatch.setattr(
        conversations.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(id="conv_1", agent_id="MainAgent", title="New Conversation")),
    )
    monkeypatch.setattr(conversations.GoalService, "create_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(
        conversations,
        "create_goal_start_follow_up_run",
        AsyncMock(return_value=SimpleNamespace(id="run_1", root_call_id="root_1")),
    )
    monkeypatch.setattr(conversations, "_goal_overview_for_snapshot", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(conversations, "_generate_title_background", _generate_title_background)
    monkeypatch.setattr(conversations, "run_goal_start_follow_up", _run_goal_start_follow_up)
    monkeypatch.setattr(conversations, "fire_and_forget", _fire_and_forget)

    try:
        await conversations.start_conversation_goal(
            GoalStartRequest(
                objective="Book a meeting with Contact A",
                criteria=[
                    {"title": "Confirm availability"},
                    {"title": "Send a calendar invite"},
                ],
            ),
            conversation_id="conv_1",
            current_user=_user(),
        )
    finally:
        if tasks:
            await asyncio.gather(*tasks)

    assert scheduled == [
        "generate conversation title",
        "goal start follow-up for conversation conv_1",
    ]
    assert title_requests == [
        (
            "conv_1",
            "Book a meeting with Contact A\n\nSuccess criteria:\n- Confirm availability\n- Send a calendar invite",
        )
    ]
    assert follow_up_calls == [
        {
            "snapshot": snapshot,
            "conversation_run_id": "run_1",
            "root_call_id": "root_1",
        }
    ]


async def test_generate_title_background_logs_success(monkeypatch: pytest.MonkeyPatch) -> None:
    infos: list[tuple[str, dict[str, object]]] = []
    generate_title = AsyncMock(return_value="Meeting with Contact A")

    def _info(message: str, **kwargs: object) -> None:
        infos.append((message, kwargs))

    monkeypatch.setattr(conversations.title_service, "generate_title", generate_title)
    monkeypatch.setattr(conversations.logger, "info", _info)

    await conversations._generate_title_background("conv_1", "Book a meeting with Contact A")

    generate_title.assert_awaited_once_with("Book a meeting with Contact A", "conv_1", max_length=60)
    assert infos == [
        (
            "Conversation title generation completed",
            {
                "event": "conversation_title_generation_completed",
                "data": {"conversation_id": "conv_1"},
            },
        )
    ]


def test_log_title_generation_error_includes_exception_context(monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: list[tuple[str, dict[str, object]]] = []

    def _warning(message: str, **kwargs: object) -> None:
        warnings.append((message, kwargs))

    monkeypatch.setattr(conversations.logger, "warning", _warning)

    captured_exc: RuntimeError | None = None
    try:
        raise RuntimeError("title service failed")
    except RuntimeError as exc:
        captured_exc = exc
        conversations._log_title_generation_error("conv_1")(exc)

    assert captured_exc is not None
    assert warnings == [
        (
            "Conversation title generation failed",
            {
                "exc_info": (RuntimeError, captured_exc, captured_exc.__traceback__),
                "event": "conversation_title_generation_failed",
                "data": {"conversation_id": "conv_1"},
            },
        )
    ]


def test_goal_title_seed_omits_criteria_heading_when_empty() -> None:
    snapshot = _snapshot().model_copy(update={"criteria": []})

    assert conversations._goal_title_seed(snapshot) == "Book a meeting with Contact A"


def test_goal_title_seed_sorts_nullable_ordinal_last() -> None:
    snapshot = _snapshot().model_copy(
        update={
            "criteria": [
                GoalCriterionData.model_construct(
                    id="gcrit_3",
                    goal_id="goal_1",
                    title="Share the agenda",
                    status="pending",
                    ordinal=None,
                    created_at=_now(),
                    updated_at=_now(),
                ),
                *_snapshot().criteria,
            ]
        }
    )

    assert conversations._goal_title_seed(snapshot) == (
        "Book a meeting with Contact A\n\nSuccess criteria:\n"
        "- Confirm availability\n"
        "- Send a calendar invite\n"
        "- Share the agenda"
    )
