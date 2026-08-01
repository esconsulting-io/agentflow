from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from framework.database.base import GoalBackgroundTurnCountsData
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.services.goal_background_run_guard import enforce_goal_background_turn_budget
from framework.services.goal_continuation_runner import (
    goal_continuation_follow_up_call_id,
    run_goal_continuation_follow_up,
)
from framework.services.goal_progress_follow_up import goal_progress_follow_up_call_id, run_goal_progress_follow_up
from framework.services.goal_service import GoalContinuationRequestRecord
from framework.services.goal_start_follow_up import goal_start_follow_up_call_id, run_goal_start_follow_up
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.postgresql_helpers import compile_postgresql_sql, make_postgresql_db
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_NOW = datetime(2026, 7, 26, 12, 0, 0)
_GOAL_ID = RealTestDataFactory.create_unique_id("goal")
_CONVERSATION_ID = RealTestDataFactory.create_unique_id("conv")
_USER_ID = canonical_test_user_id(RealTestDataFactory.create_unique_id("auth0"))


def _snapshot(*, status: str = "in_progress", version: int = 4) -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id=_GOAL_ID,
            conversation_id=_CONVERSATION_ID,
            objective="Prepare the renewal recommendation",
            status=status,
            version=version,
            created_by_user_id=_USER_ID,
            created_at=_NOW - timedelta(days=4),
            updated_at=_NOW,
        )
    )


def _waiting_snapshot(snapshot: GoalSnapshot) -> GoalSnapshot:
    return snapshot.model_copy(
        update={
            "goal": snapshot.goal.model_copy(
                update={
                    "status": "waiting",
                    "version": snapshot.goal.version + 1,
                }
            )
        }
    )


def _continuation_record(
    *,
    snapshot: GoalSnapshot | None = None,
    metadata: dict[str, Any] | None = None,
) -> GoalContinuationRequestRecord:
    return GoalContinuationRequestRecord(
        snapshot=snapshot if snapshot is not None else _snapshot(status="waiting"),
        continuation_id=RealTestDataFactory.create_unique_id("gcont"),
        idempotency_key=RealTestDataFactory.create_unique_id("callback"),
        event_type="continuation_requested",
        summary="Customer reply received",
        source_event_id=RealTestDataFactory.create_unique_id("evt"),
        actor_id=RealTestDataFactory.create_unique_id("workflow_run"),
        metadata=metadata if metadata is not None else {},
        continuation_status="active",
    )


async def test_turn_below_both_limits_proceeds_without_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from config import settings
    from framework.services import goal_background_run_guard

    record_checkpoint = AsyncMock()
    monkeypatch.setattr(settings, "GOAL_MAX_BACKGROUND_TURNS_PER_DAY", 2)
    monkeypatch.setattr(settings, "GOAL_MAX_BACKGROUND_TURNS_TOTAL", 4)
    monkeypatch.setattr(
        goal_background_run_guard.ConversationService,
        "count_goal_background_turns",
        AsyncMock(return_value=GoalBackgroundTurnCountsData(daily_count=1, total_count=3)),
    )
    monkeypatch.setattr(goal_background_run_guard.GoalService, "record_checkpoint", record_checkpoint)

    result = await enforce_goal_background_turn_budget(
        _snapshot(),
        root_call_id=RealTestDataFactory.create_unique_id("goal_progress"),
    )

    assert result is None
    record_checkpoint.assert_not_awaited()


async def test_daily_budget_records_needs_reply_waiting_checkpoint_and_uses_rolling_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config import settings
    from framework.services import goal_background_run_guard

    snapshot = _snapshot()
    waiting = _waiting_snapshot(snapshot)
    count_turns = AsyncMock(return_value=GoalBackgroundTurnCountsData(daily_count=2, total_count=3))
    record_checkpoint = AsyncMock(return_value=waiting)
    monkeypatch.setattr(settings, "GOAL_MAX_BACKGROUND_TURNS_PER_DAY", 2)
    monkeypatch.setattr(settings, "GOAL_MAX_BACKGROUND_TURNS_TOTAL", 200)
    monkeypatch.setattr(goal_background_run_guard, "utc_now_naive", lambda: _NOW)
    monkeypatch.setattr(goal_background_run_guard.ConversationService, "count_goal_background_turns", count_turns)
    monkeypatch.setattr(goal_background_run_guard.GoalService, "record_checkpoint", record_checkpoint)
    log_info = Mock()
    monkeypatch.setattr(goal_background_run_guard.logger, "info", log_info)

    root_call_id = RealTestDataFactory.create_unique_id("goal_progress")
    result = await enforce_goal_background_turn_budget(
        snapshot,
        root_call_id=root_call_id,
    )

    assert result is waiting
    count_turns.assert_awaited_once_with(
        snapshot.goal.conversation_id,
        since=_NOW - timedelta(hours=24),
        exclude_root_call_id=root_call_id,
    )
    checkpoint = record_checkpoint.await_args.args[1]
    assert checkpoint.outcome == "ask_user"
    assert checkpoint.actor_type == "system"
    assert checkpoint.attention_marker_kind == "needs_reply"
    assert checkpoint.status_message == (
        "This goal hit its automatic work limit (2 background steps today). "
        "Review the timeline and send a message to continue."
    )
    assert waiting.goal.status == "waiting"
    log_info.assert_called_once_with(
        "Goal background-turn budget exhausted",
        event="goal_turn_budget_exhausted",
        data={
            "goal_id": snapshot.goal.id,
            "daily_count": 2,
            "total_count": 3,
        },
    )


async def test_total_budget_records_waiting_checkpoint_before_another_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config import settings
    from framework.services import goal_background_run_guard

    snapshot = _snapshot()
    waiting = _waiting_snapshot(snapshot)
    record_checkpoint = AsyncMock(return_value=waiting)
    monkeypatch.setattr(settings, "GOAL_MAX_BACKGROUND_TURNS_PER_DAY", 20)
    monkeypatch.setattr(settings, "GOAL_MAX_BACKGROUND_TURNS_TOTAL", 3)
    monkeypatch.setattr(
        goal_background_run_guard.ConversationService,
        "count_goal_background_turns",
        AsyncMock(return_value=GoalBackgroundTurnCountsData(daily_count=1, total_count=3)),
    )
    monkeypatch.setattr(
        goal_background_run_guard.GoalService,
        "record_checkpoint",
        record_checkpoint,
    )

    root_call_id = RealTestDataFactory.create_unique_id("goal_progress")
    result = await enforce_goal_background_turn_budget(
        snapshot,
        root_call_id=root_call_id,
    )

    assert result is waiting
    checkpoint = record_checkpoint.await_args.args[1]
    assert checkpoint.status_message == (
        "This goal hit its lifetime automatic work limit (3 background steps). "
        "Review the timeline and send a message to continue."
    )
    assert "today" not in checkpoint.status_message


async def test_queued_goal_start_rechecks_budget_before_triggering_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_start_follow_up

    snapshot = _snapshot()
    waiting = _waiting_snapshot(snapshot)
    root_call_id = goal_start_follow_up.goal_start_follow_up_call_id(snapshot.goal.id)
    enforce_budget = AsyncMock(return_value=waiting)
    finish_run = AsyncMock()
    trigger_follow_up = AsyncMock()
    conversation_run_id = RealTestDataFactory.create_unique_id("run")
    monkeypatch.setattr(
        goal_start_follow_up,
        "load_goal_follow_up_context",
        AsyncMock(return_value=SimpleNamespace(snapshot=snapshot, request_context=SimpleNamespace())),
    )
    monkeypatch.setattr(goal_start_follow_up, "ensure_goal_background_run_slot", AsyncMock())
    monkeypatch.setattr(goal_start_follow_up, "enforce_goal_background_turn_budget", enforce_budget)
    monkeypatch.setattr(goal_start_follow_up, "finish_conversation_run_best_effort", finish_run)
    monkeypatch.setattr(goal_start_follow_up, "trigger_agent_follow_up", trigger_follow_up)

    result = await run_goal_start_follow_up(
        snapshot,
        conversation_run_id=conversation_run_id,
        root_call_id=root_call_id,
    )

    assert result is waiting
    enforce_budget.assert_awaited_once_with(snapshot, root_call_id=root_call_id)
    finish_run.assert_awaited_once_with(run_id=conversation_run_id, status="cancelled")
    trigger_follow_up.assert_not_awaited()


async def test_goal_progress_budget_breach_stops_before_run_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_progress_follow_up

    snapshot = _snapshot()
    waiting = _waiting_snapshot(snapshot)
    enforce_budget = AsyncMock(return_value=waiting)
    create_run = AsyncMock()
    trigger_follow_up = AsyncMock()
    monkeypatch.setattr(
        goal_progress_follow_up,
        "load_goal_follow_up_context",
        AsyncMock(return_value=SimpleNamespace(snapshot=snapshot, request_context=SimpleNamespace())),
    )
    monkeypatch.setattr(goal_progress_follow_up, "ensure_goal_background_run_slot", AsyncMock())
    monkeypatch.setattr(goal_progress_follow_up, "enforce_goal_background_turn_budget", enforce_budget)
    monkeypatch.setattr(goal_progress_follow_up, "_create_progress_run", create_run)
    monkeypatch.setattr(goal_progress_follow_up, "trigger_agent_follow_up", trigger_follow_up)

    result = await run_goal_progress_follow_up(snapshot)

    assert result is waiting
    create_run.assert_not_awaited()
    trigger_follow_up.assert_not_awaited()


async def test_continuation_callback_preserves_payload_and_open_wait_when_budget_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_runner

    snapshot = _snapshot(status="waiting")
    waiting = _waiting_snapshot(snapshot)
    callback_payload = {
        "wakeResult": {
            "branchId": "reply_received",
            "payload": {"messageId": RealTestDataFactory.create_unique_id("msg")},
        }
    }
    record = _continuation_record(snapshot=snapshot, metadata=callback_payload)
    ensure_slot = AsyncMock()
    enforce_budget = AsyncMock(return_value=waiting)
    complete_continuation = AsyncMock()
    create_run = AsyncMock()
    trigger_follow_up = AsyncMock()
    monkeypatch.setattr(goal_continuation_runner, "ensure_goal_background_run_slot", ensure_slot)
    monkeypatch.setattr(goal_continuation_runner, "enforce_goal_background_turn_budget", enforce_budget)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)
    monkeypatch.setattr(goal_continuation_runner, "_create_continuation_run", create_run)
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)

    result = await run_goal_continuation_follow_up(record)

    assert result is waiting
    assert record.metadata == callback_payload
    complete_continuation.assert_not_awaited()
    create_run.assert_not_awaited()
    trigger_follow_up.assert_not_awaited()


class _AggregateResult:
    def __init__(self, *, daily_count: int, total_count: int) -> None:
        self._row = SimpleNamespace(daily_count=daily_count, total_count=total_count)

    def one(self) -> SimpleNamespace:
        return self._row


class _CapturingSession:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _AggregateResult:
        self.statements.append(statement)
        with self._engine.connect() as connection:
            row = connection.execute(statement).one()
        return _AggregateResult(daily_count=row.daily_count, total_count=row.total_count)


class _SessionContext:
    def __init__(self, session: _CapturingSession) -> None:
        self._session = session

    async def __aenter__(self) -> _CapturingSession:
        return self._session

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


async def test_counting_query_covers_all_three_goal_driver_prefixes_in_one_round_trip() -> None:
    db = make_postgresql_db()
    engine = create_engine("sqlite://")
    cutoff = _NOW - timedelta(hours=24)
    excluded_root_call_id = goal_progress_follow_up_call_id(_GOAL_ID, 5)
    runs = [
        (goal_start_follow_up_call_id(_GOAL_ID), _NOW),
        (goal_progress_follow_up_call_id(_GOAL_ID, 4), _NOW),
        (goal_continuation_follow_up_call_id(_continuation_record()), _NOW - timedelta(hours=25)),
        (excluded_root_call_id, _NOW),
        (RealTestDataFactory.create_unique_id("user_turn"), _NOW),
    ]
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE conversation_runs "
                "(id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, root_call_id TEXT, started_at DATETIME NOT NULL)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO conversation_runs (id, conversation_id, root_call_id, started_at) "
                "VALUES (:id, :conversation_id, :root_call_id, :started_at)"
            ),
            [
                {
                    "id": RealTestDataFactory.create_unique_id("run"),
                    "conversation_id": _CONVERSATION_ID,
                    "root_call_id": root_call_id,
                    "started_at": started_at,
                }
                for root_call_id, started_at in runs
            ],
        )

    session = _CapturingSession(engine)
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]
    try:
        counts = await db.count_goal_background_turns(
            _CONVERSATION_ID,
            since=cutoff,
            exclude_root_call_id=excluded_root_call_id,
        )
    finally:
        engine.dispose()

    assert counts == GoalBackgroundTurnCountsData(daily_count=2, total_count=3)
    assert len(session.statements) == 1
    statement = session.statements[0]
    sql = compile_postgresql_sql(statement)
    assert "count(*) FILTER (WHERE" in sql
    assert "conversation_runs.started_at >=" in sql
    assert "conversation_runs.root_call_id !=" in sql
