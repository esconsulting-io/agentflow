from __future__ import annotations

from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from pydantic import ValidationError
import pytest

from framework.goals.conversation_markers import (
    goal_attention_marker_id,
    goal_attention_marker_kind,
    goal_user_attention_marker_kind,
)
from framework.goals.metadata import GOAL_JOURNAL_METADATA_KEY
from framework.goals.models import (
    GOAL_JOURNAL_MAX_CHARS,
    GoalCheckpoint,
    GoalContinuationCreate,
    GoalContinuationData,
    GoalContinuationRequest,
    GoalContractError,
    GoalCreate,
    GoalCriterionData,
    GoalDetailsUpdate,
    GoalEventData,
    GoalEvidence,
    GoalRunData,
    GoalSnapshot,
)
from framework.goals.transition_events import (
    GoalTransitionState,
    goal_state_digest,
    render_goal_state,
    render_goal_transition,
)
from framework.services import conversation_service as conversation_service_module, goal_service as goal_service_module
from framework.services.conversation_service import ConversationService
from framework.services.goal_service import (
    GOAL_REMINDER_LAST_MESSAGE_COUNT_KEY,
    GoalContinuationFollowUpEnqueueError,
    GoalContinuationRequestRecord,
    GoalNotFoundError,
    GoalService,
    GoalServiceError,
    GoalVersionConflictError,
)
from framework.services.goal_wake import WakeReason, continuation_wake_event_type

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 18, 12, 0, 0)


@pytest.fixture(autouse=True)
def _single_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    # Stream wakes after these writes resolve the tenant the way ``get_database`` does.
    monkeypatch.setenv("TENANT", "tenant_a")


@pytest.fixture(autouse=True)
def persisted_system_events(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record durable conversation events and stub the state capture they need.

    ``_capture_transition_state`` issues real SQL, which the stub sessions in
    this module do not implement; it is replaced with the post-mutation
    snapshot each path already produces. The real transition renderer and the
    real emission decision still run, and every ``write_system_event`` call is
    recorded here so tests can assert exactly what was persisted.

    The recorded list also stands in for the conversation itself: the emission
    decision reads the state digest off the newest persisted transition part, so
    the reader below serves it back out of what was actually recorded. An
    in-memory list is the honest model here -- the whole point of the digest
    living on the persisted event is that a write nobody made leaves no digest.
    """
    recorded: list[dict[str, Any]] = []

    async def _capture_transition_state(
        _session: Any,
        goal_id: str,
        *,
        snapshot: GoalSnapshot | None = None,
    ) -> GoalTransitionState:
        return GoalTransitionState(snapshot=snapshot if snapshot is not None else _snapshot())

    async def _write_system_event(**kwargs: Any) -> None:
        recorded.append(kwargs)

    async def _latest_transition_part(conversation_id: str, id_prefix: str) -> Any:
        for event in reversed(recorded):
            if event["kind"] is goal_service_module.SystemEventKind.GOAL_TRANSITION and str(
                event["part_id"]
            ).startswith(id_prefix):
                return SimpleNamespace(extra_metadata=dict(event["metadata"]))
        return None

    monkeypatch.setattr(GoalService, "_capture_transition_state", staticmethod(_capture_transition_state))
    monkeypatch.setattr(goal_service_module, "write_system_event", _write_system_event)
    monkeypatch.setattr(
        goal_service_module.ConversationService,
        "get_latest_conversation_part_by_id_prefix",
        staticmethod(_latest_transition_part),
    )
    return recorded


def _goal_transitions(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event for event in events if event["kind"] == goal_service_module.SystemEventKind.GOAL_TRANSITION]


class _Session:
    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


class _Db:
    def __init__(self, session: _Session) -> None:
        self._session = session

    def async_session_factory(self) -> _Session:
        return self._session


class _GoalIdResult:
    def __init__(self, goal_id: str | None) -> None:
        self._goal_id = goal_id

    def scalar_one_or_none(self) -> str | None:
        return self._goal_id


class _GoalLookupSession(_Session):
    def __init__(self, goal_id: str | None) -> None:
        super().__init__()
        self.goal_id = goal_id
        self.sql: str | None = None
        self.params: dict[str, Any] | None = None

    async def execute(self, statement: Any, params: dict[str, Any]) -> _GoalIdResult:
        self.sql = str(statement)
        self.params = dict(params)
        return _GoalIdResult(self.goal_id)


class _MappingResult:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row

    def mappings(self) -> _MappingResult:
        return self

    def one_or_none(self) -> dict[str, Any] | None:
        return self.row


def _goal(version: int = 3) -> GoalRunData:
    return GoalRunData(
        id="goal_1",
        conversation_id="conv_1",
        objective="Finish the rollout",
        status="in_progress",
        version=version,
        extra_metadata={},
        created_at=_now(),
        updated_at=_now(),
    )


async def test_goal_metadata_cannot_forge_attention_reminder_state() -> None:
    metadata = {
        "attention_reminders": {
            "count": 1,
            "last_sent_at": _now().isoformat(),
            "original_status_message": "Forged",
        }
    }

    with pytest.raises(GoalServiceError, match="reserved for system reminders"):
        await GoalService.create_goal(
            GoalCreate(
                conversation_id="conv_1",
                objective="Finish the rollout",
                actor_type="user",
                actor_id="user_1",
                metadata=metadata,
            )
        )
    with pytest.raises(GoalServiceError, match="reserved for system reminders"):
        await GoalService.update_goal_details(
            "goal_1",
            GoalDetailsUpdate(
                expected_version=3,
                actor_type="user",
                summary="Forge reminder state",
                metadata=metadata,
            ),
        )
    with pytest.raises(GoalServiceError, match="reserved for system reminders"):
        await GoalService.record_checkpoint(
            "goal_1",
            GoalCheckpoint(
                expected_version=3,
                outcome="ask_user",
                actor_type="agent",
                status_message="Forged",
                attention_marker_kind="needs_reply",
                metadata=metadata,
            ),
        )


def _continuation(status: str = "active", *, goal_version: int = 3) -> GoalContinuationData:
    return GoalContinuationData(
        id="gcont_1",
        goal_id="goal_1",
        conversation_id="conv_1",
        goal_version=goal_version,
        status=status,
        summary="Waiting for Contact A to reply",
        workflow_id="workflow_1",
        workflow_run_id="run_1",
        created_at=_now(),
        updated_at=_now(),
    )


def _snapshot(status: str = "waiting") -> GoalSnapshot:
    return GoalSnapshot(goal=_goal().model_copy(update={"status": status}))


async def test_conversation_service_rejects_goal_summary_metadata_before_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _get_database() -> object:
        raise AssertionError("metadata validation should run before database access")

    monkeypatch.setattr(conversation_service_module, "get_database", _get_database)

    with pytest.raises(ValueError, match="reserved goal metadata keys"):
        await ConversationService.update_conversation("conv_1", metadata={"active_goal_id": "goal_1"})


async def test_get_latest_conversation_goal_reads_latest_goal_without_open_status_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _GoalLookupSession("goal_completed")
    snapshot = _snapshot()

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> GoalSnapshot:
        assert _session is session
        assert goal_id == "goal_completed"
        return snapshot

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))

    assert await GoalService.get_latest_conversation_goal("conv_1") is snapshot
    assert session.sql is not None
    assert "status IN" not in session.sql
    assert "archived_at IS NULL" in session.sql
    assert "ORDER BY updated_at DESC, created_at DESC" in session.sql
    assert session.params == {"conversation_id": "conv_1"}


async def test_update_goal_journal_rejects_oversize_journal_before_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _get_database() -> object:
        raise AssertionError("journal validation should run before database access")

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)

    with pytest.raises(GoalServiceError, match=f"journal cannot exceed {GOAL_JOURNAL_MAX_CHARS} characters"):
        await GoalService.update_goal_journal(
            "goal_1",
            expected_version=1,
            triggered_by_id="call_1",
            summary="Updated working memory",
            journal="x" * (GOAL_JOURNAL_MAX_CHARS + 1),
        )


async def test_update_goal_journal_does_not_overwrite_current_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _JournalSession(_Session):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def execute(self, statement: Any, params: dict[str, Any]) -> _UpdateGoalResult:
            self.calls.append((str(statement), dict(params)))
            return _UpdateGoalResult(
                {
                    **_goal(version=4).model_dump(),
                    "current_summary": "Existing progress summary",
                    "extra_metadata": {"goal_journal": "Remember the user's preference."},
                    "updated_at": _now(),
                }
            )

    session = _JournalSession()
    snapshot = _snapshot("in_progress").model_copy(
        update={"goal": _goal(version=4).model_copy(update={"current_summary": "Existing progress summary"})}
    )

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=3).model_copy(update={"current_summary": "Existing progress summary"})

    async def _append_event(*_args: object, **_kwargs: object) -> int:
        return 42

    async def _refresh_conversation_goal_summary(*_args: object, **_kwargs: object) -> None:
        return None

    async def _project_goal_attention_marker(*_args: object, **kwargs: Any) -> None:
        assert kwargs["resolve_when_absent"] is False

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> GoalSnapshot:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", AsyncMock())
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_project_goal_attention_marker", staticmethod(_project_goal_attention_marker))
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))

    result = await GoalService.update_goal_journal(
        "goal_1",
        expected_version=3,
        triggered_by_id="call_1",
        summary="Updated working memory",
        journal="Remember the user's preference.",
    )

    assert result.goal.current_summary == "Existing progress summary"
    sql, params = session.calls[0]
    assert "current_summary" not in sql
    assert "current_summary" not in params
    assert session.committed is True


async def test_update_goal_details_updates_definition_and_records_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deadline = datetime.now() + timedelta(days=3)

    class _DetailsSession(_Session):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def execute(self, statement: Any, params: dict[str, Any]) -> _UpdateGoalResult:
            self.calls.append((str(statement), dict(params)))
            return _UpdateGoalResult(
                {
                    **_goal(version=4).model_dump(),
                    "objective": "Finish the rollout and send the customer summary",
                    "current_summary": "Scope and deadline updated.",
                    "deadline_at": deadline,
                    "extra_metadata": {"operating_boundaries": "Draft external messages before sending."},
                    "updated_at": _now(),
                }
            )

    session = _DetailsSession()
    snapshot = _snapshot("in_progress").model_copy(
        update={
            "goal": _goal(version=4).model_copy(
                update={
                    "objective": "Finish the rollout and send the customer summary",
                    "current_summary": "Scope and deadline updated.",
                    "deadline_at": deadline,
                    "extra_metadata": {"operating_boundaries": "Draft external messages before sending."},
                }
            )
        }
    )
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=3)

    async def _append_event(_session: _Session, **kwargs: Any) -> int:
        calls.append(("append_event", kwargs))
        return 43

    async def _refresh_conversation_goal_summary(_session: _Session, **kwargs: Any) -> None:
        calls.append(("project_conversation_goal_snapshot", kwargs))

    async def _project_goal_attention_marker(_session: _Session, **kwargs: Any) -> None:
        calls.append(("project_goal_attention_marker", kwargs))

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> GoalSnapshot:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", AsyncMock())
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(GoalService, "_has_event_idempotency_key", AsyncMock(return_value=False))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_project_goal_attention_marker", staticmethod(_project_goal_attention_marker))
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))

    result = await GoalService.update_goal_details(
        "goal_1",
        GoalDetailsUpdate(
            expected_version=3,
            actor_type="agent",
            actor_id="tool_call_1",
            summary="Scope and deadline updated.",
            objective="Finish the rollout and send the customer summary",
            deadline_at=deadline,
            metadata={"operating_boundaries": "Draft external messages before sending."},
            idempotency_key="goal_update:goal_1:tool_call_1",
        ),
    )

    assert result is snapshot
    sql, params = session.calls[0]
    assert "objective = :objective" in sql
    assert params["objective"] == "Finish the rollout and send the customer summary"
    assert params["deadline_at"] == deadline
    assert json.loads(params["extra_metadata"]) == {"operating_boundaries": "Draft external messages before sending."}
    assert session.committed is True
    assert calls[0][0] == "append_event"
    assert calls[0][1]["event_type"] == "details_updated"
    assert calls[0][1]["payload"] == {
        "summary": "Scope and deadline updated.",
        "updates": {
            "deadline_at": deadline.isoformat(),
            "metadata": {"operating_boundaries": "Draft external messages before sending."},
            "objective": "Finish the rollout and send the customer summary",
        },
    }
    assert calls[2][1]["resolve_when_absent"] is False


async def test_try_mark_goal_reminder_injected_updates_cadence_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ReminderSession(_Session):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def execute(self, statement: Any, params: dict[str, Any]) -> _MappingResult:
            self.calls.append((str(statement), dict(params)))
            if len(self.calls) == 1:
                return _MappingResult({"extra_metadata": {GOAL_REMINDER_LAST_MESSAGE_COUNT_KEY: 1}})
            return _MappingResult(None)

    session = _ReminderSession()

    async def _get_database() -> _Db:
        return _Db(session)

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)

    marked = await GoalService.try_mark_goal_reminder_injected("goal_1", message_count=12, interval=10)

    assert marked is True
    assert session.committed is True
    assert len(session.calls) == 2
    assert session.calls[0][1] == {"goal_id": "goal_1"}
    assert session.calls[1][1] == {
        "goal_id": "goal_1",
        "extra_metadata": json.dumps(
            {GOAL_REMINDER_LAST_MESSAGE_COUNT_KEY: 12},
            separators=(",", ":"),
            sort_keys=True,
        ),
    }
    assert "UPDATE goal_runs" in session.calls[1][0]


async def test_try_mark_goal_reminder_injected_returns_false_when_not_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ReminderSession(_Session):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def execute(self, _statement: Any, _params: dict[str, Any]) -> _MappingResult:
            self.calls += 1
            return _MappingResult({"extra_metadata": {GOAL_REMINDER_LAST_MESSAGE_COUNT_KEY: 1}})

    session = _ReminderSession()

    async def _get_database() -> _Db:
        return _Db(session)

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)

    marked = await GoalService.try_mark_goal_reminder_injected("goal_1", message_count=5, interval=10)

    assert marked is False
    assert session.committed is True
    assert session.calls == 1


async def test_try_mark_goal_reminder_injected_initializes_missing_cadence_without_reminder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ReminderSession(_Session):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def execute(self, statement: Any, params: dict[str, Any]) -> _MappingResult:
            self.calls.append((str(statement), dict(params)))
            if len(self.calls) == 1:
                return _MappingResult({"extra_metadata": {}})
            return _MappingResult(None)

    session = _ReminderSession()

    async def _get_database() -> _Db:
        return _Db(session)

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)

    marked = await GoalService.try_mark_goal_reminder_injected("goal_1", message_count=5, interval=10)

    assert marked is False
    assert session.committed is True
    assert len(session.calls) == 2


async def test_pause_then_resume_cancels_wait_and_enqueues_one_reassessment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    current_goal = _goal(version=3)
    calls: list[tuple[str, dict[str, Any]]] = []
    notifications: list[str] = []
    continuation_status = "active"
    enqueue_progress = AsyncMock()

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_current_open_goal_for_update(_session: _Session, conversation_id: str) -> GoalRunData:
        assert _session is session
        assert conversation_id == "conv_1"
        return current_goal

    async def _update_goal_run(_session: _Session, **kwargs: Any) -> GoalRunData:
        nonlocal current_goal
        calls.append(("update_goal_run", kwargs))
        current_goal = current_goal.model_copy(
            update={
                "status": kwargs["status"],
                "version": kwargs["version"],
                "current_status_message": kwargs["status_message"],
            }
        )
        return current_goal

    async def _close_open_continuations(_session: _Session, **kwargs: Any) -> list[GoalContinuationData]:
        nonlocal continuation_status
        calls.append(("close_open_continuations", kwargs))
        continuation_status = "cancelled"
        return [_continuation(status="cancelled")]

    async def _append_event(_session: _Session, **kwargs: Any) -> int:
        calls.append(("append_event", kwargs))
        return 8

    async def _refresh_conversation_goal_summary(_session: _Session, **kwargs: Any) -> None:
        calls.append(("project_conversation_goal_snapshot", kwargs))

    async def _project_goal_attention_marker(_session: _Session, **kwargs: Any) -> None:
        calls.append(("project_goal_attention_marker", kwargs))

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> GoalSnapshot:
        assert goal_id == "goal_1"
        return GoalSnapshot(goal=current_goal)

    async def _notify(conversation_id: str) -> None:
        notifications.append(conversation_id)

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(
        GoalService, "_fetch_current_open_goal_for_update", staticmethod(_fetch_current_open_goal_for_update)
    )
    monkeypatch.setattr(GoalService, "_update_goal_run", staticmethod(_update_goal_run))
    monkeypatch.setattr(GoalService, "_close_open_continuations", staticmethod(_close_open_continuations))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_project_goal_attention_marker", staticmethod(_project_goal_attention_marker))
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(
        goal_service_module,
        "enqueue_goal_progress_follow_up",
        enqueue_progress,
        raising=False,
    )

    paused = await GoalService.pause_conversation_goal(
        "conv_1",
        user_id="auth0|user_test",
        status_message="Paused by user.",
    )

    assert paused.goal.status == "paused"
    assert continuation_status == "cancelled"
    assert [call[0] for call in calls] == [
        "update_goal_run",
        "close_open_continuations",
        "append_event",
        "project_conversation_goal_snapshot",
        "project_goal_attention_marker",
    ]
    assert calls[0][1]["status"] == "paused"
    assert calls[1][1] == {"goal_id": "goal_1", "status": "cancelled", "now": _now()}
    assert calls[2][1]["event_type"] == "paused"
    assert calls[2][1]["actor_id"] == "auth0|user_test"
    assert calls[3][1]["status"] == "paused"

    resumed = await GoalService.resume_conversation_goal(
        "conv_1",
        user_id="auth0|user_test",
        status_message="Resume the rollout.",
    )

    assert resumed.goal.status == "in_progress"
    assert continuation_status == "cancelled"
    assert session.committed is True
    assert notifications == ["conv_1", "conv_1"]
    assert [call[0] for call in calls[5:]] == [
        "update_goal_run",
        "append_event",
        "project_conversation_goal_snapshot",
        "project_goal_attention_marker",
    ]
    assert calls[5][1]["status"] == "in_progress"
    assert calls[6][1]["event_type"] == "resumed"
    enqueue_progress.assert_awaited_once_with(
        snapshot=resumed,
        reason_key="resumed",
        run_user_id="auth0|user_test",
    )


async def test_reopen_conversation_goal_enqueues_one_progress_reassessment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    goal = _goal(version=3).model_copy(update={"status": "completed", "created_by_user_id": "auth0|user_test"})
    reopened_goal = goal.model_copy(update={"status": "in_progress", "version": 4, "completed_at": None})
    snapshot = GoalSnapshot(goal=reopened_goal)
    enqueue_progress = AsyncMock()

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_latest_unarchived_goal_for_update(
        _session: _Session,
        conversation_id: str,
    ) -> GoalRunData:
        assert _session is session
        assert conversation_id == "conv_1"
        return goal

    async def _reopen_goal_run(_session: _Session, **_kwargs: Any) -> GoalRunData:
        return reopened_goal

    async def _append_event(_session: _Session, **_kwargs: Any) -> int:
        return 9

    async def _no_op(*_args: object, **_kwargs: object) -> None:
        return None

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> GoalSnapshot:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", AsyncMock())
    monkeypatch.setattr(
        GoalService,
        "_fetch_latest_unarchived_goal_for_update",
        staticmethod(_fetch_latest_unarchived_goal_for_update),
    )
    monkeypatch.setattr(GoalService, "_reopen_goal_run", staticmethod(_reopen_goal_run))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(GoalService, "_refresh_conversation_goal_summary", staticmethod(_no_op))
    monkeypatch.setattr(GoalService, "_project_goal_attention_marker", staticmethod(_no_op))
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))
    monkeypatch.setattr(
        goal_service_module,
        "enqueue_goal_progress_follow_up",
        enqueue_progress,
        raising=False,
    )

    result = await GoalService.reopen_conversation_goal(
        "conv_1",
        triggered_by_id="auth0|user_test",
        run_user_id="auth0|user_test",
        status_message="Reopened by user.",
    )

    assert result is snapshot
    assert session.committed is True
    enqueue_progress.assert_awaited_once_with(
        snapshot=snapshot,
        reason_key="reopened",
        run_user_id="auth0|user_test",
    )


async def test_cancel_conversation_goal_records_user_checkpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    paused = _snapshot("paused")
    cancelled = _snapshot("cancelled").model_copy(
        update={"goal": _goal(version=4).model_copy(update={"status": "cancelled", "cancelled_at": _now()})}
    )
    record_checkpoint = AsyncMock(return_value=cancelled)
    monkeypatch.setattr(GoalService, "get_latest_conversation_goal", AsyncMock(return_value=paused))
    monkeypatch.setattr(GoalService, "record_checkpoint", record_checkpoint)

    result = await GoalService.cancel_conversation_goal(
        "conv_1",
        user_id="auth0|goal-controller",
    )

    assert result is cancelled
    record_checkpoint.assert_awaited_once()
    goal_id, checkpoint = record_checkpoint.await_args.args
    assert goal_id == "goal_1"
    assert checkpoint.expected_version == 3
    assert checkpoint.outcome == "cancel"
    assert checkpoint.actor_type == "user"
    assert checkpoint.actor_id == "auth0|goal-controller"
    assert checkpoint.status_message == "Cancelled by user."


async def test_cancel_conversation_goal_rejects_terminal_goal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        GoalService,
        "get_latest_conversation_goal",
        AsyncMock(return_value=_snapshot("cancelled")),
    )
    record_checkpoint = AsyncMock()
    monkeypatch.setattr(GoalService, "record_checkpoint", record_checkpoint)

    with pytest.raises(GoalNotFoundError, match="has no open goal"):
        await GoalService.cancel_conversation_goal(
            "conv_1",
            user_id="auth0|goal-controller",
        )

    record_checkpoint.assert_not_awaited()


async def test_cancel_conversation_goal_rejects_empty_status_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(GoalService, "get_latest_conversation_goal", AsyncMock(return_value=_snapshot("waiting")))
    record_checkpoint = AsyncMock()
    monkeypatch.setattr(GoalService, "record_checkpoint", record_checkpoint)

    with pytest.raises(ValidationError, match="status_message"):
        await GoalService.cancel_conversation_goal(
            "conv_1",
            user_id="auth0|goal-controller",
            status_message="",
        )

    record_checkpoint.assert_not_awaited()


async def test_create_continuation_rejects_closed_duplicate_idempotency_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=3)

    async def _fetch_continuation_by_idempotency_key(
        _session: _Session,
        *,
        goal_id: str,
        idempotency_key: str,
    ) -> GoalContinuationData:
        assert _session is session
        assert goal_id == "goal_1"
        assert idempotency_key == "wait_reply_1"
        return _continuation(status="failed")

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(
        GoalService,
        "_fetch_continuation_by_idempotency_key",
        staticmethod(_fetch_continuation_by_idempotency_key),
    )
    with pytest.raises(GoalServiceError, match="already exists but is failed"):
        await GoalService.create_continuation(
            GoalContinuationCreate(
                goal_id="goal_1",
                summary="Waiting for Contact A to reply",
                actor_type="agent",
                actor_id="call_1",
                workflow_id="workflow_1",
                idempotency_key="wait_reply_1",
            )
        )

    assert session.committed is False


async def test_record_checkpoint_rejects_stale_expected_version_before_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    criteria_called = False
    update_called = False

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert goal_id == "goal_1"
        return _goal(version=3)

    async def _fetch_criteria_for_update(*_args: object, **_kwargs: object) -> list[Any]:
        nonlocal criteria_called
        criteria_called = True
        return []

    async def _update_goal_run(*_args: object, **_kwargs: object) -> GoalRunData:
        nonlocal update_called
        update_called = True
        return _goal(version=4)

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(GoalService, "_fetch_criteria_for_update", staticmethod(_fetch_criteria_for_update))
    monkeypatch.setattr(GoalService, "_update_goal_run", staticmethod(_update_goal_run))

    checkpoint = GoalCheckpoint(expected_version=2, outcome="continue", actor_type="agent", summary="Still working")

    with pytest.raises(GoalVersionConflictError, match="expected 2, current version is 3"):
        await GoalService.record_checkpoint("goal_1", checkpoint)

    assert criteria_called is False
    assert update_called is False
    assert session.committed is False


async def test_record_checkpoint_rejects_zero_criteria_before_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    update_goal_run = AsyncMock()
    append_event = AsyncMock()

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert goal_id == "goal_1"
        return _goal(version=3)

    async def _fetch_criteria_for_update(_session: _Session, goal_id: str) -> list[Any]:
        assert goal_id == "goal_1"
        return []

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(GoalService, "_fetch_criteria_for_update", staticmethod(_fetch_criteria_for_update))
    monkeypatch.setattr(GoalService, "_update_goal_run", staticmethod(update_goal_run))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(append_event))

    checkpoint = GoalCheckpoint(
        expected_version=3,
        outcome="complete",
        actor_type="agent",
        summary="The objective appears complete.",
        evidence=[
            GoalEvidence(
                source_type="conversation_part",
                source_id="part_1",
                summary="The assistant reported the objective complete.",
            )
        ],
    )

    with pytest.raises(GoalContractError, match="update_goal_criteria"):
        await GoalService.record_checkpoint("goal_1", checkpoint)

    update_goal_run.assert_not_awaited()
    append_event.assert_not_awaited()
    assert session.committed is False


async def test_record_checkpoint_returns_snapshot_for_duplicate_idempotency_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    update_called = False
    snapshot = _snapshot()
    notifications: list[tuple[str, bool]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert goal_id == "goal_1"
        return _goal(version=4)

    async def _has_event_idempotency_key(_session: _Session, *, goal_id: str, idempotency_key: str) -> bool:
        assert goal_id == "goal_1"
        assert idempotency_key == "goal_turn_1"
        return True

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> GoalSnapshot:
        assert goal_id == "goal_1"
        return snapshot

    async def _update_goal_run(*_args: object, **_kwargs: object) -> GoalRunData:
        nonlocal update_called
        update_called = True
        return _goal(version=5)

    async def _notify(conversation_id: str) -> None:
        notifications.append((conversation_id, session.committed))

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(GoalService, "_has_event_idempotency_key", staticmethod(_has_event_idempotency_key))
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))
    monkeypatch.setattr(GoalService, "_update_goal_run", staticmethod(_update_goal_run))

    checkpoint = GoalCheckpoint(
        expected_version=3,
        outcome="continue",
        actor_type="agent",
        summary="Still working",
        idempotency_key="goal_turn_1",
    )

    assert await GoalService.record_checkpoint("goal_1", checkpoint) is snapshot
    assert update_called is False
    assert session.committed is True
    assert notifications == []


async def test_record_checkpoint_duplicate_completed_retries_completion_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    completed_goal = _goal(version=4).model_copy(
        update={
            "status": "completed",
            "current_summary": "Done.",
            "completed_at": _now() + timedelta(minutes=2),
        }
    )
    snapshot = _snapshot().model_copy(update={"goal": completed_goal})
    completion_events: list[tuple[str, bool]] = []
    notifications: list[tuple[str, bool]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert goal_id == "goal_1"
        return _goal(version=4)

    async def _has_event_idempotency_key(_session: _Session, *, goal_id: str, idempotency_key: str) -> bool:
        assert goal_id == "goal_1"
        assert idempotency_key == "goal_turn_1"
        return True

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> GoalSnapshot:
        assert goal_id == "goal_1"
        return snapshot

    async def _add_goal_completed_system_event_best_effort(goal: GoalRunData) -> None:
        completion_events.append((goal.id, session.committed))

    async def _notify(conversation_id: str) -> None:
        notifications.append((conversation_id, session.committed))

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(GoalService, "_has_event_idempotency_key", staticmethod(_has_event_idempotency_key))
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))
    monkeypatch.setattr(
        GoalService,
        "_add_goal_completed_system_event_best_effort",
        staticmethod(_add_goal_completed_system_event_best_effort),
    )

    checkpoint = GoalCheckpoint(
        expected_version=3,
        outcome="complete",
        actor_type="agent",
        summary="Done.",
        idempotency_key="goal_turn_1",
        evidence=[
            GoalEvidence(
                source_type="conversation_part",
                source_id="part_1",
                summary="Assistant completed the goal.",
            )
        ],
    )

    assert await GoalService.record_checkpoint("goal_1", checkpoint) is snapshot
    assert session.committed is True
    assert completion_events == [("goal_1", True)]
    assert notifications == []


async def test_record_checkpoint_keeps_active_continuations_open_after_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    snapshot = _snapshot()
    notifications: list[tuple[str, bool]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=3).model_copy(update={"status": "waiting"})

    async def _fetch_criteria_for_update(_session: _Session, goal_id: str) -> list[Any]:
        assert _session is session
        assert goal_id == "goal_1"
        return []

    async def _update_goal_run(_session: _Session, **kwargs: Any) -> GoalRunData:
        assert _session is session
        assert kwargs["status"] == "in_progress"
        return _goal(version=4)

    async def _append_event(_session: _Session, **_kwargs: Any) -> int:
        assert _session is session
        return 42

    async def _refresh_conversation_goal_summary(*_args: object, **_kwargs: object) -> None:
        return None

    async def _close_open_continuations(_session: _Session, **_kwargs: Any) -> None:
        assert _session is session
        raise AssertionError("active checkpoints must keep open continuations")

    async def _project_goal_attention_marker(*_args: object, **_kwargs: object) -> None:
        return None

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> object:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    async def _notify(conversation_id: str) -> None:
        notifications.append((conversation_id, session.committed))

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(GoalService, "_fetch_criteria_for_update", staticmethod(_fetch_criteria_for_update))
    monkeypatch.setattr(GoalService, "_update_goal_run", staticmethod(_update_goal_run))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_close_open_continuations", staticmethod(_close_open_continuations))
    monkeypatch.setattr(GoalService, "_project_goal_attention_marker", staticmethod(_project_goal_attention_marker))
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))

    checkpoint = GoalCheckpoint(expected_version=3, outcome="continue", actor_type="agent", summary="Reply handled")

    assert await GoalService.record_checkpoint("goal_1", checkpoint) is snapshot
    assert session.committed is True
    assert notifications == [("conv_1", True)]


async def test_record_cancel_checkpoint_closes_continuations_and_records_user_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    goal = _goal(version=3).model_copy(update={"status": "waiting"})
    cancelled_goal = goal.model_copy(
        update={
            "status": "cancelled",
            "version": 4,
            "cancelled_at": _now(),
            "updated_at": _now(),
        }
    )
    snapshot = GoalSnapshot(goal=cancelled_goal)
    continuation = _continuation()
    calls: list[tuple[str, dict[str, Any]]] = []
    transport_cancellations: list[tuple[list[GoalContinuationData], str]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return goal

    async def _fetch_criteria_for_update(_session: _Session, goal_id: str) -> list[Any]:
        assert _session is session
        assert goal_id == "goal_1"
        return []

    async def _update_goal_run(_session: _Session, **kwargs: Any) -> GoalRunData:
        calls.append(("update_goal_run", kwargs))
        return cancelled_goal

    async def _append_event(_session: _Session, **kwargs: Any) -> int:
        calls.append(("append_event", kwargs))
        return 42

    async def _refresh_conversation_goal_summary(_session: _Session, **kwargs: Any) -> None:
        calls.append(("project_conversation_goal_snapshot", kwargs))

    async def _close_open_continuations(_session: _Session, **kwargs: Any) -> list[GoalContinuationData]:
        calls.append(("close_open_continuations", kwargs))
        return [continuation]

    async def _project_goal_attention_marker(_session: _Session, **kwargs: Any) -> None:
        calls.append(("project_goal_attention_marker", kwargs))

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> GoalSnapshot:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    async def _cancel_transports(
        continuations: list[GoalContinuationData],
        *,
        reason: str,
    ) -> None:
        transport_cancellations.append((continuations, reason))

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", AsyncMock())
    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(GoalService, "_fetch_criteria_for_update", staticmethod(_fetch_criteria_for_update))
    monkeypatch.setattr(GoalService, "_update_goal_run", staticmethod(_update_goal_run))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_close_open_continuations", staticmethod(_close_open_continuations))
    monkeypatch.setattr(GoalService, "_project_goal_attention_marker", staticmethod(_project_goal_attention_marker))
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))
    monkeypatch.setattr(
        GoalService,
        "_cancel_transports_for_closed_continuations",
        staticmethod(_cancel_transports),
    )

    result = await GoalService.record_checkpoint(
        "goal_1",
        GoalCheckpoint(
            expected_version=3,
            outcome="cancel",
            actor_type="user",
            actor_id="auth0|goal-controller",
            status_message="Cancelled by user.",
        ),
    )

    assert result is snapshot
    assert session.committed is True
    assert snapshot.goal.status == "cancelled"
    assert snapshot.goal.cancelled_at == _now()
    call_map = dict(calls)
    assert call_map["update_goal_run"]["status"] == "cancelled"
    assert call_map["append_event"]["event_type"] == "checkpointed"
    assert call_map["append_event"]["actor_type"] == "user"
    assert call_map["append_event"]["actor_id"] == "auth0|goal-controller"
    assert call_map["close_open_continuations"] == {
        "goal_id": "goal_1",
        "status": "cancelled",
        "now": _now(),
    }
    assert transport_cancellations == [
        ([continuation], "AgentFlow goal checkpointed cancelled."),
    ]


async def test_record_checkpoint_wait_keeps_active_continuation_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    snapshot = _snapshot()
    append_calls: list[dict[str, Any]] = []
    expected_fire_at = _now() + timedelta(hours=1)

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=3).model_copy(update={"status": "in_progress"})

    async def _fetch_criteria_for_update(_session: _Session, goal_id: str) -> list[Any]:
        assert _session is session
        assert goal_id == "goal_1"
        return []

    async def _update_goal_run(_session: _Session, **kwargs: Any) -> GoalRunData:
        assert _session is session
        assert kwargs["status"] == "waiting"
        return _goal(version=4).model_copy(update={"status": "waiting"})

    async def _append_event(_session: _Session, **kwargs: Any) -> int:
        assert _session is session
        append_calls.append(kwargs)
        return 42

    async def _refresh_conversation_goal_summary(*_args: object, **_kwargs: object) -> None:
        return None

    async def _close_open_continuations(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("wait checkpoints must keep the active continuation alive")

    async def _project_goal_attention_marker(*_args: object, **_kwargs: object) -> None:
        return None

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> object:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(GoalService, "_fetch_criteria_for_update", staticmethod(_fetch_criteria_for_update))
    monkeypatch.setattr(GoalService, "_update_goal_run", staticmethod(_update_goal_run))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_close_open_continuations", staticmethod(_close_open_continuations))
    monkeypatch.setattr(GoalService, "_project_goal_attention_marker", staticmethod(_project_goal_attention_marker))
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))

    checkpoint = GoalCheckpoint(
        expected_version=3,
        outcome="wait",
        actor_type="workflow",
        actor_id="run_1",
        summary="Waiting for Contact A to reply",
        status_message="Waiting for Contact A to reply",
        expected_fire_at=expected_fire_at,
    )

    assert await GoalService.record_checkpoint("goal_1", checkpoint) is snapshot
    assert append_calls[0]["actor_type"] == "workflow"
    assert append_calls[0]["actor_id"] == "run_1"
    assert append_calls[0]["payload"]["expected_fire_at"] == expected_fire_at.isoformat()
    assert session.committed is True


async def test_record_checkpoint_ask_user_persists_review_contract_and_projects_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    snapshot = _snapshot()
    update_calls: list[dict[str, Any]] = []
    append_calls: list[dict[str, Any]] = []
    marker_calls: list[dict[str, Any]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=3).model_copy(update={"status": "in_progress"})

    async def _fetch_criteria_for_update(_session: _Session, goal_id: str) -> list[Any]:
        assert _session is session
        assert goal_id == "goal_1"
        return []

    async def _update_goal_run(_session: _Session, **kwargs: Any) -> GoalRunData:
        assert _session is session
        update_calls.append(kwargs)
        assert kwargs["status"] == "waiting"
        return _goal(version=4).model_copy(update={"status": "waiting"})

    async def _append_event(_session: _Session, **kwargs: Any) -> int:
        assert _session is session
        append_calls.append(kwargs)
        return 42

    async def _refresh_conversation_goal_summary(*_args: object, **_kwargs: object) -> None:
        return None

    async def _close_open_continuations(_session: _Session, **_kwargs: Any) -> None:
        assert _session is session
        raise AssertionError("ask-user checkpoints must keep active continuations open")

    async def _project_goal_attention_marker(_session: _Session, **kwargs: Any) -> None:
        assert _session is session
        marker_calls.append(kwargs)

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> object:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(GoalService, "_fetch_criteria_for_update", staticmethod(_fetch_criteria_for_update))
    monkeypatch.setattr(GoalService, "_update_goal_run", staticmethod(_update_goal_run))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_close_open_continuations", staticmethod(_close_open_continuations))
    monkeypatch.setattr(GoalService, "_project_goal_attention_marker", staticmethod(_project_goal_attention_marker))
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))

    checkpoint = GoalCheckpoint(
        expected_version=3,
        outcome="ask_user",
        actor_type="agent",
        summary="Review the email draft and send it or reply with edits.",
        status_message="Review the email draft and send it or reply with edits.",
        attention_marker_kind="needs_review",
        source_event_id="artifact:art_email_1",
        metadata={"waiting_on_artifact": {"artifact_id": "art_email_1"}},
    )

    assert await GoalService.record_checkpoint("goal_1", checkpoint) is snapshot
    assert update_calls[0]["summary"] == checkpoint.summary
    assert update_calls[0]["metadata"] == checkpoint.metadata
    assert append_calls[0]["source_event_id"] == "artifact:art_email_1"
    assert append_calls[0]["payload"]["summary"] == checkpoint.summary
    assert append_calls[0]["payload"]["metadata"] == checkpoint.metadata
    assert marker_calls[0]["marker_kind"] == "needs_review"
    assert session.committed is True


async def test_record_checkpoint_adds_goal_completed_event_before_stream_notification(
    monkeypatch: pytest.MonkeyPatch,
    persisted_system_events: list[dict[str, Any]],
) -> None:
    session = _Session()
    completed_goal = _goal(version=4).model_copy(
        update={
            "status": "completed",
            "current_summary": "The requested poem was delivered.",
            "completed_at": _now() + timedelta(minutes=7),
        }
    )
    snapshot = _snapshot().model_copy(update={"goal": completed_goal})
    side_effects: list[tuple[str, bool]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=3)

    async def _fetch_criteria_for_update(_session: _Session, goal_id: str) -> list[Any]:
        assert _session is session
        assert goal_id == "goal_1"
        return [
            GoalCriterionData(
                id="gcrit_1",
                goal_id="goal_1",
                title="Deliver the requested poem",
                status="satisfied",
                ordinal=0,
                created_at=_now(),
                updated_at=_now(),
            )
        ]

    async def _update_goal_run(_session: _Session, **kwargs: Any) -> GoalRunData:
        assert _session is session
        assert kwargs["status"] == "completed"
        return completed_goal

    async def _append_event(_session: _Session, **_kwargs: Any) -> int:
        assert _session is session
        return 42

    async def _refresh_conversation_goal_summary(*_args: object, **_kwargs: object) -> None:
        return None

    async def _close_open_continuations(_session: _Session, **kwargs: Any) -> None:
        assert _session is session
        assert kwargs["status"] == "cancelled"

    async def _project_goal_attention_marker(*_args: object, **_kwargs: object) -> None:
        return None

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> GoalSnapshot:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    async def _add_goal_completed_system_event(goal: GoalRunData) -> None:
        side_effects.append((f"event:{goal.id}", session.committed))

    async def _notify(conversation_id: str) -> None:
        side_effects.append((f"notify:{conversation_id}", session.committed))

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(GoalService, "_fetch_criteria_for_update", staticmethod(_fetch_criteria_for_update))
    monkeypatch.setattr(GoalService, "_update_goal_run", staticmethod(_update_goal_run))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_close_open_continuations", staticmethod(_close_open_continuations))
    monkeypatch.setattr(GoalService, "_project_goal_attention_marker", staticmethod(_project_goal_attention_marker))
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))
    monkeypatch.setattr(
        GoalService,
        "_add_goal_completed_system_event",
        staticmethod(_add_goal_completed_system_event),
    )

    checkpoint = GoalCheckpoint(
        expected_version=3,
        outcome="complete",
        actor_type="agent",
        summary="The requested poem was delivered.",
        evidence=[
            GoalEvidence(
                source_type="conversation_part",
                source_id="part_1",
                summary="Assistant provided the completed response.",
            )
        ],
    )

    assert await GoalService.record_checkpoint("goal_1", checkpoint) is snapshot
    assert session.committed is True
    assert side_effects == [("event:goal_1", True), ("notify:conv_1", True)]
    # The model-facing transition rides the same appended goal event sequence
    # and is written before the customer-facing completion card.
    transitions = _goal_transitions(persisted_system_events)
    assert len(transitions) == 1
    assert transitions[0]["part_id"] == "goal_transition_goal_1_42"
    assert transitions[0]["trigger_display"] == "Goal completed"
    assert "Status: completed" in transitions[0]["body"]


async def test_write_goal_transition_event_persists_one_history_part_per_goal_event(
    persisted_system_events: list[dict[str, Any]],
) -> None:
    after = GoalTransitionState(snapshot=_snapshot(status="blocked"))

    await GoalService._write_goal_transition_event(
        event_type="checkpointed",
        after=after,
        event_sequence=7,
    )

    (captured,) = persisted_system_events
    assert captured["conversation_id"] == "conv_1"
    assert captured["part_id"] == "goal_transition_goal_1_7"
    assert captured["kind"] == goal_service_module.SystemEventKind.GOAL_TRANSITION
    # What the body *says* is `test_goal_transition_events`' contract; what this
    # path owns is that it persists exactly what the renderer produced.
    rendered = render_goal_transition(event_type="checkpointed", previous_state_digest=None, after=after)
    assert rendered is not None
    assert captured["trigger_display"] == rendered.trigger_display
    assert captured["body"] == rendered.body
    assert captured["attrs"] == {"goal_id": "goal_1", "transition": "checkpointed"}
    assert captured["metadata"] == {
        "goal_id": "goal_1",
        "goal_status": "blocked",
        "goal_version": 3,
        "goal_event_type": "checkpointed",
        "goal_event_sequence": 7,
        # The digest the next transition compares against, so a lost write is
        # visible as a missing digest rather than as silence.
        "goal_state_digest": goal_state_digest(render_goal_state(after)),
    }


async def test_write_goal_transition_event_persists_nothing_when_the_state_is_unchanged(
    persisted_system_events: list[dict[str, Any]],
) -> None:
    state = GoalTransitionState(snapshot=_snapshot())

    await GoalService._write_goal_transition_event(event_type="checkpointed", after=state, event_sequence=8)
    assert len(persisted_system_events) == 1

    for event_type in ("checkpointed", "journal_updated", "criteria_updated", "continuation_closed"):
        await GoalService._write_goal_transition_event(
            event_type=event_type,
            after=state,
            event_sequence=9,
        )

    assert len(persisted_system_events) == 1


async def test_write_goal_transition_event_never_fails_the_committed_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _write_system_event(**_kwargs: Any) -> None:
        raise RuntimeError("history unavailable")

    monkeypatch.setattr(goal_service_module, "write_system_event", _write_system_event)

    await GoalService._write_goal_transition_event(
        event_type="created",
        after=GoalTransitionState(snapshot=_snapshot()),
        event_sequence=1,
    )


async def test_a_lost_transition_write_is_repaired_by_the_next_goal_mode_read(
    monkeypatch: pytest.MonkeyPatch,
    persisted_system_events: list[dict[str, Any]],
) -> None:
    """A failed event write must not leave the model permanently behind.

    Writing the transition is best-effort after the goal transaction commits,
    and its part id is derived from that event's sequence, so no later
    transition ever rewrites it. Before the reconcile, a single failed write
    meant the state change reached durable goal storage and never reached the
    model at all.

    Reconciling on read closes it: the goal state is still committed, and the
    next goal-mode turn compares the current rendering against the digest on
    the newest persisted transition -- which is missing -- and writes it.
    """
    snapshot = _snapshot(status="blocked")
    state = GoalTransitionState(snapshot=snapshot)

    async def _failing_write(**_kwargs: Any) -> None:
        raise RuntimeError("history unavailable")

    monkeypatch.setattr(goal_service_module, "write_system_event", _failing_write)
    await GoalService._write_goal_transition_event(event_type="checkpointed", after=state, event_sequence=11)

    # Nothing reached history, and nothing raised: the goal transaction is
    # already committed and must not be failed by a rendering problem.
    assert persisted_system_events == []

    # Now the next goal-mode turn reads the goal.
    monkeypatch.undo()
    recorded: list[dict[str, Any]] = []

    async def _write_system_event(**kwargs: Any) -> None:
        recorded.append(kwargs)

    async def _latest_transition_part(_conversation_id: str, id_prefix: str) -> Any:
        for event in reversed(recorded):
            if str(event["part_id"]).startswith(id_prefix):
                return SimpleNamespace(extra_metadata=dict(event["metadata"]))
        return None

    monkeypatch.setattr(goal_service_module, "write_system_event", _write_system_event)
    monkeypatch.setattr(
        goal_service_module.ConversationService,
        "get_latest_conversation_part_by_id_prefix",
        staticmethod(_latest_transition_part),
    )
    monkeypatch.setattr(
        GoalService,
        "_capture_transition_state",
        staticmethod(AsyncMock(return_value=state)),
    )
    monkeypatch.setattr(
        GoalService,
        "list_recent_events",
        staticmethod(AsyncMock(return_value=[SimpleNamespace(sequence=11, event_type="checkpointed")])),
    )
    monkeypatch.setattr(goal_service_module, "get_database", AsyncMock(return_value=_Db(_Session())))

    await GoalService.reconcile_goal_state_event(snapshot)

    (repaired,) = recorded
    assert repaired["part_id"] == "goal_transition_goal_1_11"
    assert "Status: blocked" in repaired["body"]

    # And it is not written twice: the digest is now there.
    await GoalService.reconcile_goal_state_event(snapshot)
    assert len(recorded) == 1


async def test_add_goal_completed_system_event_includes_duration_and_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _add_system_event_part(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(goal_service_module, "write_system_event", _add_system_event_part)
    goal = _goal(version=4).model_copy(
        update={
            "status": "completed",
            "current_summary": "The assistant provided a 9-line poem.",
            "completed_at": _now() + timedelta(minutes=7, seconds=30),
        }
    )

    await GoalService._add_goal_completed_system_event(goal)

    assert captured["conversation_id"] == "conv_1"
    assert captured["part_id"] == "goal_completed_goal_1"
    assert captured["kind"] == goal_service_module.SystemEventKind.GOAL_COMPLETED
    assert captured["trigger_display"] == "Goal completed in 7 minutes"
    assert captured["metadata"] == {
        "goal_id": "goal_1",
        "duration_seconds": 450,
    }
    assert captured["attrs"] == {
        "goal_id": "goal_1",
        "duration_seconds": 450,
    }
    assert captured["body"] == (
        "Goal completed in 7 minutes\n\nObjective: Finish the rollout\n\nSummary: The assistant provided a 9-line poem."
    )
    assert captured["internal_action"] == goal_service_module.OpenConversationGoalSystemEventAction(
        label="Open goal",
        conversation_id="conv_1",
    )


async def test_archive_conversation_goal_clears_summary_without_remembering_last_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    archived_goal = _goal(version=4).model_copy(
        update={
            "archived_at": _now(),
            "current_status_message": "Archived by user.",
        }
    )
    snapshot = _snapshot().model_copy(update={"goal": archived_goal})
    summary_refresh_calls: list[dict[str, Any]] = []
    notifications: list[tuple[str, bool]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_latest_unarchived_goal_for_update(_session: _Session, conversation_id: str) -> GoalRunData:
        assert _session is session
        assert conversation_id == "conv_1"
        return _goal(version=3)

    async def _archive_goal_run(_session: _Session, **kwargs: Any) -> GoalRunData:
        assert _session is session
        assert kwargs["goal"].id == "goal_1"
        assert kwargs["version"] == 4
        return archived_goal

    async def _close_open_continuations(_session: _Session, **kwargs: Any) -> None:
        assert _session is session
        assert kwargs == {"goal_id": "goal_1", "status": "cancelled", "now": _now()}

    async def _append_event(_session: _Session, **kwargs: Any) -> int:
        assert _session is session
        assert kwargs["event_type"] == "archived"
        return 43

    async def _refresh_conversation_goal_summary(_session: _Session, **kwargs: Any) -> None:
        assert _session is session
        summary_refresh_calls.append(kwargs)

    async def _project_goal_attention_marker(_session: _Session, **kwargs: Any) -> None:
        assert _session is session
        assert kwargs["goal"] is archived_goal

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> GoalSnapshot:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    async def _notify(conversation_id: str) -> None:
        notifications.append((conversation_id, session.committed))

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(
        GoalService,
        "_fetch_latest_unarchived_goal_for_update",
        staticmethod(_fetch_latest_unarchived_goal_for_update),
    )
    monkeypatch.setattr(GoalService, "_archive_goal_run", staticmethod(_archive_goal_run))
    monkeypatch.setattr(GoalService, "_close_open_continuations", staticmethod(_close_open_continuations))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_project_goal_attention_marker", staticmethod(_project_goal_attention_marker))
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))

    assert await GoalService.archive_conversation_goal("conv_1", user_id="auth0|user") is snapshot

    assert summary_refresh_calls == [
        {
            "conversation_id": "conv_1",
            "goal_id": "goal_1",
            "status": "in_progress",
            "version": 4,
            "event_sequence": 43,
            "now": _now(),
            "remember_as_last": False,
        }
    ]
    assert session.committed is True
    assert notifications == [("conv_1", True)]


async def test_archive_conversation_goal_raises_when_summary_has_no_conversation_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    archived_goal = _goal(version=4).model_copy(update={"archived_at": _now()})
    notified = False

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_latest_unarchived_goal_for_update(_session: _Session, conversation_id: str) -> GoalRunData:
        assert _session is session
        assert conversation_id == "conv_missing"
        return _goal(version=3).model_copy(update={"conversation_id": "conv_missing"})

    async def _archive_goal_run(_session: _Session, **_kwargs: Any) -> GoalRunData:
        assert _session is session
        return archived_goal.model_copy(update={"conversation_id": "conv_missing"})

    async def _close_open_continuations(*_args: object, **_kwargs: object) -> None:
        return None

    async def _append_event(*_args: object, **_kwargs: object) -> int:
        return 43

    async def _refresh_conversation_goal_summary(*_args: object, **_kwargs: object) -> None:
        raise GoalServiceError("Conversation conv_missing not found while projecting goal goal_1")

    async def _notify(_conversation_id: str) -> None:
        nonlocal notified
        notified = True

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(
        GoalService,
        "_fetch_latest_unarchived_goal_for_update",
        staticmethod(_fetch_latest_unarchived_goal_for_update),
    )
    monkeypatch.setattr(GoalService, "_archive_goal_run", staticmethod(_archive_goal_run))
    monkeypatch.setattr(GoalService, "_close_open_continuations", staticmethod(_close_open_continuations))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )

    with pytest.raises(GoalServiceError, match="Conversation conv_missing not found"):
        await GoalService.archive_conversation_goal("conv_missing", user_id="auth0|user")

    assert session.committed is False
    assert notified is False


async def test_record_continuation_request_records_callback_and_refreshes_goal_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    snapshot = _snapshot()
    append_calls: list[dict[str, Any]] = []
    summary_refresh_calls: list[dict[str, Any]] = []
    notifications: list[tuple[str, bool]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_continuation_for_update(_session: _Session, continuation_id: str) -> GoalContinuationData:
        assert _session is session
        assert continuation_id == "gcont_1"
        return _continuation()

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=3).model_copy(update={"status": "waiting"})

    async def _fetch_event_by_idempotency_key(*_args: object, **_kwargs: object) -> None:
        return None

    async def _append_event(_session: _Session, **kwargs: Any) -> int:
        assert _session is session
        append_calls.append(kwargs)
        return 42

    async def _mark_continuation_completed(_session: _Session, **kwargs: Any) -> GoalContinuationData:
        assert _session is session
        assert kwargs == {"continuation_id": "gcont_1", "now": _now()}
        return _continuation(status="completed")

    async def _append_continuation_closed_event(_session: _Session, **kwargs: Any) -> int:
        assert _session is session
        assert kwargs["goal"].id == "goal_1"
        assert kwargs["continuation"].id == "gcont_1"
        assert kwargs["previous_status"] == "active"
        assert kwargs["actor_type"] == "workflow"
        assert kwargs["actor_id"] == "run_1"
        assert kwargs["now"] == _now()
        return 43

    async def _refresh_conversation_goal_summary(_session: _Session, **kwargs: Any) -> None:
        assert _session is session
        summary_refresh_calls.append(kwargs)

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> object:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    async def _notify(conversation_id: str) -> None:
        notifications.append((conversation_id, session.committed))

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(
        GoalService,
        "_fetch_continuation_for_update",
        staticmethod(_fetch_continuation_for_update),
    )
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(
        GoalService,
        "_fetch_event_by_idempotency_key",
        staticmethod(_fetch_event_by_idempotency_key),
    )
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(GoalService, "_mark_continuation_completed", staticmethod(_mark_continuation_completed))
    monkeypatch.setattr(
        GoalService,
        "_append_continuation_closed_event",
        staticmethod(_append_continuation_closed_event),
    )
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))

    result = await GoalService.record_continuation_request(
        "gcont_1",
        GoalContinuationRequest(
            actor_id="run_1",
            summary="Contact A replied",
            source_event_id="reply_1",
            idempotency_key="reply_1",
            metadata={"message_id": "msg_1"},
        ),
        goal_id="goal_1",
        wake_reason=WakeReason.EVENT_FIRED,
    )

    assert isinstance(result, GoalContinuationRequestRecord)
    assert result.snapshot is snapshot
    assert result.event_type == "continuation_requested"
    assert result.should_run_follow_up is True
    assert result.continuation_id == "gcont_1"
    assert result.idempotency_key == "reply_1"
    assert result.summary == "Contact A replied"
    assert result.source_event_id == "reply_1"
    assert result.actor_type == "workflow"
    assert result.actor_id == "run_1"
    assert result.metadata == {"message_id": "msg_1"}
    assert result.continuation_status == "completed"
    assert append_calls == [
        {
            "event_type": "continuation_requested",
            "goal_id": "goal_1",
            "conversation_id": "conv_1",
            "actor_type": "workflow",
            "actor_id": "run_1",
            "from_status": None,
            "to_status": None,
            "from_version": 3,
            "to_version": 3,
            "source_event_id": "reply_1",
            "idempotency_key": "reply_1",
            "payload": {
                "continuation_id": "gcont_1",
                "summary": "Contact A replied",
                "metadata": {"message_id": "msg_1"},
            },
            "evidence": [],
            "now": _now(),
        }
    ]
    assert summary_refresh_calls == [
        {
            "conversation_id": "conv_1",
            "goal_id": "goal_1",
            "status": "waiting",
            "version": 3,
            "event_sequence": 43,
            "now": _now(),
        }
    ]
    assert session.committed is True
    assert notifications == [("conv_1", True)]


@pytest.mark.parametrize(("archived_at", "expect_summary_refresh"), [(None, True), (_now(), False)])
async def test_record_continuation_request_refreshes_only_visible_goal_summary(
    monkeypatch: pytest.MonkeyPatch,
    archived_at: datetime | None,
    expect_summary_refresh: bool,
) -> None:
    session = _Session()
    snapshot = _snapshot()
    append_calls: list[dict[str, Any]] = []
    summary_refresh_calls: list[dict[str, Any]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_continuation_for_update(_session: _Session, continuation_id: str) -> GoalContinuationData:
        assert _session is session
        assert continuation_id == "gcont_1"
        return _continuation(status="completed")

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=3).model_copy(update={"status": "waiting", "archived_at": archived_at})

    async def _fetch_event_by_idempotency_key(*_args: object, **_kwargs: object) -> None:
        return None

    async def _append_event(_session: _Session, **kwargs: Any) -> int:
        assert _session is session
        append_calls.append(kwargs)
        return 43

    async def _mark_continuation_completed(*_args: object, **_kwargs: object) -> GoalContinuationData:
        raise AssertionError("ignored continuation requests must not close the continuation again")

    async def _refresh_conversation_goal_summary(_session: _Session, **kwargs: Any) -> None:
        assert _session is session
        summary_refresh_calls.append(kwargs)

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> object:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(
        GoalService,
        "_fetch_continuation_for_update",
        staticmethod(_fetch_continuation_for_update),
    )
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(
        GoalService,
        "_fetch_event_by_idempotency_key",
        staticmethod(_fetch_event_by_idempotency_key),
    )
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(GoalService, "_mark_continuation_completed", staticmethod(_mark_continuation_completed))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))

    result = await GoalService.record_continuation_request(
        "gcont_1",
        GoalContinuationRequest(
            actor_id="run_retry",
            summary="Duplicate callback after completion",
            source_event_id="reply_2",
            idempotency_key="reply_2",
        ),
        goal_id="goal_1",
        wake_reason=WakeReason.EVENT_FIRED,
    )

    assert result.snapshot is snapshot
    assert result.event_type == "continuation_ignored"
    assert result.should_run_follow_up is False
    assert result.continuation_status == "completed"
    expected_reason = "goal_is_archived" if archived_at is not None else "continuation_is_closed"
    assert append_calls == [
        {
            "event_type": "continuation_ignored",
            "goal_id": "goal_1",
            "conversation_id": "conv_1",
            "actor_type": "workflow",
            "actor_id": "run_retry",
            "from_status": None,
            "to_status": None,
            "from_version": 3,
            "to_version": 3,
            "source_event_id": "reply_2",
            "idempotency_key": "reply_2",
            "payload": {
                "continuation_id": "gcont_1",
                "summary": "Duplicate callback after completion",
                "reason": expected_reason,
            },
            "evidence": [],
            "now": _now(),
        }
    ]
    expected_summary_refresh = [
        {
            "conversation_id": "conv_1",
            "goal_id": "goal_1",
            "status": "waiting",
            "version": 3,
            "event_sequence": 43,
            "now": _now(),
        }
    ]
    assert summary_refresh_calls == (expected_summary_refresh if expect_summary_refresh else [])
    assert session.committed is True


async def test_record_continuation_request_accepts_active_continuation_armed_at_older_goal_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    snapshot = _snapshot()
    append_calls: list[dict[str, Any]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_continuation_for_update(_session: _Session, continuation_id: str) -> GoalContinuationData:
        assert _session is session
        assert continuation_id == "gcont_1"
        return _continuation(goal_version=2)

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=3).model_copy(update={"status": "waiting"})

    async def _fetch_event_by_idempotency_key(*_args: object, **_kwargs: object) -> None:
        return None

    async def _append_event(_session: _Session, **kwargs: Any) -> int:
        assert _session is session
        append_calls.append(kwargs)
        return 44

    async def _mark_continuation_completed(*_args: object, **_kwargs: object) -> GoalContinuationData:
        return _continuation(status="completed", goal_version=2)

    async def _append_continuation_closed_event(*_args: object, **_kwargs: object) -> int:
        return 45

    async def _refresh_conversation_goal_summary(*_args: object, **_kwargs: object) -> None:
        return None

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> object:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(
        GoalService,
        "_fetch_continuation_for_update",
        staticmethod(_fetch_continuation_for_update),
    )
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(
        GoalService,
        "_fetch_event_by_idempotency_key",
        staticmethod(_fetch_event_by_idempotency_key),
    )
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(GoalService, "_mark_continuation_completed", staticmethod(_mark_continuation_completed))
    monkeypatch.setattr(
        GoalService,
        "_append_continuation_closed_event",
        staticmethod(_append_continuation_closed_event),
    )
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))

    result = await GoalService.record_continuation_request(
        "gcont_1",
        GoalContinuationRequest(actor_id="run_1", source_event_id="reply_old", idempotency_key="reply_old"),
        goal_id="goal_1",
        wake_reason=WakeReason.EVENT_FIRED,
    )

    assert result.snapshot is snapshot
    assert result.event_type == "continuation_requested"
    assert result.should_run_follow_up is True
    assert result.continuation_status == "completed"
    assert "reason" not in append_calls[0]["payload"]
    assert session.committed is True


async def test_record_continuation_request_ignores_workflow_run_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    snapshot = _snapshot()
    append_calls: list[dict[str, Any]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_continuation_for_update(_session: _Session, continuation_id: str) -> GoalContinuationData:
        assert _session is session
        assert continuation_id == "gcont_1"
        return _continuation()

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=3).model_copy(update={"status": "waiting"})

    async def _fetch_event_by_idempotency_key(*_args: object, **_kwargs: object) -> None:
        return None

    async def _append_event(_session: _Session, **kwargs: Any) -> int:
        assert _session is session
        append_calls.append(kwargs)
        return 45

    async def _mark_continuation_completed(*_args: object, **_kwargs: object) -> GoalContinuationData:
        raise AssertionError("mismatched callbacks must not complete the continuation")

    async def _refresh_conversation_goal_summary(*_args: object, **_kwargs: object) -> None:
        return None

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> object:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(
        GoalService,
        "_fetch_continuation_for_update",
        staticmethod(_fetch_continuation_for_update),
    )
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(
        GoalService,
        "_fetch_event_by_idempotency_key",
        staticmethod(_fetch_event_by_idempotency_key),
    )
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(GoalService, "_mark_continuation_completed", staticmethod(_mark_continuation_completed))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))

    result = await GoalService.record_continuation_request(
        "gcont_1",
        GoalContinuationRequest(actor_id="wrong_run", source_event_id="reply_bad", idempotency_key="reply_bad"),
        goal_id="goal_1",
        wake_reason=WakeReason.EVENT_FIRED,
    )

    assert result.snapshot is snapshot
    assert result.event_type == "continuation_ignored"
    assert result.should_run_follow_up is False
    assert append_calls[0]["payload"]["reason"] == "workflow_run_mismatch"
    assert session.committed is True


class _CloseContinuationResult:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def mappings(self) -> _CloseContinuationResult:
        return self

    def one_or_none(self) -> dict[str, Any] | None:
        return self._row

    def all(self) -> list[dict[str, Any]]:
        return [self._row] if self._row is not None else []


class _CloseContinuationSession(_Session):
    def __init__(self, row: dict[str, Any] | None) -> None:
        super().__init__()
        self.row = row
        self.sql: str | None = None
        self.params: dict[str, Any] | None = None

    async def execute(self, statement: Any, params: dict[str, Any]) -> _CloseContinuationResult:
        self.sql = str(statement)
        self.params = dict(params)
        return _CloseContinuationResult(self.row)


@pytest.mark.parametrize(
    ("actor_type", "actor_id", "message"),
    [
        ("invalid", "actor_1", "Unsupported goal actor type"),
        ("system", None, "actor_id must be a non-empty exact string"),
        ("system", " actor_1", "actor_id must be a non-empty exact string"),
    ],
)
async def test_close_continuation_rejects_invalid_actor_identity_before_db(
    actor_type: Any,
    actor_id: str | None,
    message: str,
) -> None:
    with pytest.raises(GoalServiceError, match=message):
        await GoalService.close_continuation(
            "gcont_1",
            status="failed",
            actor_type=actor_type,
            actor_id=actor_id,
        )


async def test_close_continuation_marks_one_active_continuation_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    append_calls: list[dict[str, Any]] = []
    summary_refresh_calls: list[dict[str, Any]] = []
    cancel_calls: list[dict[str, str]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_continuation_for_update(_session: _Session, continuation_id: str) -> GoalContinuationData:
        assert _session is session
        assert continuation_id == "gcont_1"
        return _continuation()

    async def _close_continuation(_session: _Session, **kwargs: Any) -> GoalContinuationData:
        assert _session is session
        assert kwargs == {"continuation_id": "gcont_1", "status": "failed", "now": _now()}
        return _continuation(status="failed").model_copy(update={"failed_at": _now()})

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=3).model_copy(update={"status": "waiting"})

    async def _append_event(_session: _Session, **kwargs: Any) -> int:
        assert _session is session
        append_calls.append(kwargs)
        return 46

    async def _refresh_conversation_goal_summary(_session: _Session, **kwargs: Any) -> None:
        assert _session is session
        summary_refresh_calls.append(kwargs)

    async def _cancel_goal_external_wait_best_effort(**kwargs: str) -> None:
        cancel_calls.append(kwargs)

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(
        "framework.services.goal_workflow_cancellation.cancel_goal_external_wait_best_effort",
        _cancel_goal_external_wait_best_effort,
    )
    monkeypatch.setattr(GoalService, "_fetch_continuation_for_update", staticmethod(_fetch_continuation_for_update))
    monkeypatch.setattr(GoalService, "_close_continuation", staticmethod(_close_continuation))
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )

    result = await GoalService.close_continuation(
        "gcont_1",
        status="failed",
        actor_type="system",
        actor_id="goal_workflow_primitives",
    )

    assert result is not None
    assert result.status == "failed"
    assert result.failed_at == _now()
    assert append_calls == [
        {
            "event_type": "continuation_closed",
            "goal_id": "goal_1",
            "conversation_id": "conv_1",
            "actor_type": "system",
            "actor_id": "goal_workflow_primitives",
            "from_status": None,
            "to_status": None,
            "from_version": 3,
            "to_version": 3,
            "source_event_id": "run_1",
            "idempotency_key": None,
            "payload": {"continuation_id": "gcont_1", "previous_status": "active", "status": "failed"},
            "evidence": [],
            "now": _now(),
        }
    ]
    assert summary_refresh_calls == [
        {
            "conversation_id": "conv_1",
            "goal_id": "goal_1",
            "status": "waiting",
            "version": 3,
            "event_sequence": 46,
            "now": _now(),
        }
    ]
    assert session.committed is True
    assert cancel_calls == [
        {"workflow_run_id": "run_1", "reason": "AgentFlow goal continuation failed."},
    ]


async def test_complete_continuation_refreshes_goal_summary_for_panel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    append_calls: list[dict[str, Any]] = []
    summary_refresh_calls: list[dict[str, Any]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_continuation_for_update(_session: _Session, continuation_id: str) -> GoalContinuationData:
        assert _session is session
        assert continuation_id == "gcont_1"
        return _continuation()

    async def _mark_continuation_completed(_session: _Session, **kwargs: Any) -> GoalContinuationData:
        assert _session is session
        assert kwargs == {"continuation_id": "gcont_1", "now": _now()}
        return _continuation(status="completed").model_copy(update={"completed_at": _now()})

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=4).model_copy(update={"status": "in_progress"})

    async def _append_event(_session: _Session, **kwargs: Any) -> int:
        assert _session is session
        append_calls.append(kwargs)
        return 47

    async def _refresh_conversation_goal_summary(_session: _Session, **kwargs: Any) -> None:
        assert _session is session
        summary_refresh_calls.append(kwargs)

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(GoalService, "_fetch_continuation_for_update", staticmethod(_fetch_continuation_for_update))
    monkeypatch.setattr(GoalService, "_mark_continuation_completed", staticmethod(_mark_continuation_completed))
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )

    result = await GoalService.complete_continuation(
        "gcont_1",
        actor_type="workflow",
        actor_id="callback_run_1",
    )

    assert result is not None
    assert result.status == "completed"
    assert append_calls == [
        {
            "event_type": "continuation_closed",
            "goal_id": "goal_1",
            "conversation_id": "conv_1",
            "actor_type": "workflow",
            "actor_id": "callback_run_1",
            "from_status": None,
            "to_status": None,
            "from_version": 4,
            "to_version": 4,
            "source_event_id": "run_1",
            "idempotency_key": None,
            "payload": {"continuation_id": "gcont_1", "previous_status": "active", "status": "completed"},
            "evidence": [],
            "now": _now(),
        }
    ]
    assert summary_refresh_calls == [
        {
            "conversation_id": "conv_1",
            "goal_id": "goal_1",
            "status": "in_progress",
            "version": 4,
            "event_sequence": 47,
            "now": _now(),
        }
    ]
    assert session.committed is True


async def test_close_open_continuations_uses_boolean_timestamp_markers() -> None:
    session = _CloseContinuationSession(None)

    await GoalService._close_open_continuations(
        session,
        goal_id="goal_1",
        status="cancelled",
        now=_now(),
    )

    assert session.sql is not None
    assert "WHEN :mark_cancelled" in session.sql
    assert "WHEN :mark_failed" in session.sql
    assert "WHEN :status = 'cancelled'" not in session.sql
    assert session.params == {
        "goal_id": "goal_1",
        "status": "cancelled",
        "updated_at": _now(),
        "mark_cancelled": True,
        "mark_failed": False,
    }


async def test_record_continuation_workflow_link_persists_generated_primitive_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _continuation().model_dump()
    row["workflow_id"] = "journey_1"
    row["workflow_run_id"] = "inst_1"
    session = _CloseContinuationSession(row)

    async def _get_database() -> _Db:
        return _Db(session)

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)

    result = await GoalService.record_continuation_workflow_link(
        "gcont_1",
        workflow_id="journey_1",
        workflow_run_id="inst_1",
    )

    assert result.workflow_id == "journey_1"
    assert result.workflow_run_id == "inst_1"
    assert session.sql is not None
    assert "SET workflow_id = :workflow_id" in session.sql
    assert "workflow_id IS NULL OR workflow_id = :workflow_id" in session.sql
    assert "workflow_run_id IS NULL OR workflow_run_id = :workflow_run_id" in session.sql
    assert session.params == {
        "continuation_id": "gcont_1",
        "workflow_id": "journey_1",
        "workflow_run_id": "inst_1",
        "updated_at": _now(),
    }
    assert session.committed is True


async def test_record_continuation_request_duplicate_event_returns_existing_record_for_seed_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    snapshot = _snapshot()
    summary_refresh_calls: list[dict[str, Any]] = []
    notifications: list[tuple[str, bool]] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _fetch_continuation_for_update(_session: _Session, continuation_id: str) -> GoalContinuationData:
        assert _session is session
        assert continuation_id == "gcont_1"
        return _continuation()

    async def _fetch_goal_for_update(_session: _Session, goal_id: str) -> GoalRunData:
        assert _session is session
        assert goal_id == "goal_1"
        return _goal(version=3).model_copy(update={"status": "waiting"})

    async def _fetch_event_by_idempotency_key(_session: _Session, **kwargs: Any) -> GoalEventData:
        assert _session is session
        assert kwargs == {"goal_id": "goal_1", "idempotency_key": "reply_1"}
        return GoalEventData(
            id="gevt_1",
            goal_id="goal_1",
            conversation_id="conv_1",
            sequence=7,
            event_type="continuation_requested",
            actor_type="workflow",
            actor_id="stored_run_1",
            from_status=None,
            to_status=None,
            from_version=3,
            to_version=3,
            source_event_id="stored_reply_1",
            idempotency_key="reply_1",
            payload={
                "continuation_id": "gcont_1",
                "summary": "Stored reply summary",
                "metadata": {"message_id": "stored_msg_1"},
            },
            evidence=[],
            created_at=_now(),
        )

    async def _append_event(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("duplicate request must not append another event")

    async def _mark_continuation_completed(_session: _Session, **kwargs: Any) -> GoalContinuationData:
        assert _session is session
        assert kwargs == {"continuation_id": "gcont_1", "now": _now()}
        return _continuation(status="completed")

    async def _append_continuation_closed_event(_session: _Session, **kwargs: Any) -> int:
        assert _session is session
        assert kwargs["goal"].id == "goal_1"
        assert kwargs["continuation"].id == "gcont_1"
        assert kwargs["previous_status"] == "active"
        assert kwargs["actor_type"] == "workflow"
        assert kwargs["actor_id"] == "stored_run_1"
        assert kwargs["now"] == _now()
        return 8

    async def _refresh_conversation_goal_summary(_session: _Session, **kwargs: Any) -> None:
        assert _session is session
        summary_refresh_calls.append(kwargs)

    async def _fetch_snapshot(_session: _Session, goal_id: str) -> object:
        assert _session is session
        assert goal_id == "goal_1"
        return snapshot

    async def _notify(conversation_id: str) -> None:
        notifications.append((conversation_id, session.committed))

    monkeypatch.setattr(goal_service_module, "utc_now_naive", _now)
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(
        GoalService,
        "_fetch_continuation_for_update",
        staticmethod(_fetch_continuation_for_update),
    )
    monkeypatch.setattr(GoalService, "_fetch_goal_for_update", staticmethod(_fetch_goal_for_update))
    monkeypatch.setattr(
        GoalService,
        "_fetch_event_by_idempotency_key",
        staticmethod(_fetch_event_by_idempotency_key),
    )
    monkeypatch.setattr(GoalService, "_append_event", staticmethod(_append_event))
    monkeypatch.setattr(GoalService, "_mark_continuation_completed", staticmethod(_mark_continuation_completed))
    monkeypatch.setattr(
        GoalService,
        "_append_continuation_closed_event",
        staticmethod(_append_continuation_closed_event),
    )
    monkeypatch.setattr(
        GoalService,
        "_refresh_conversation_goal_summary",
        staticmethod(_refresh_conversation_goal_summary),
    )
    monkeypatch.setattr(GoalService, "_fetch_snapshot", staticmethod(_fetch_snapshot))

    result = await GoalService.record_continuation_request(
        "gcont_1",
        GoalContinuationRequest(
            actor_id="retry_run_1",
            summary="Retry summary should not replace the stored event",
            source_event_id="retry_reply_1",
            idempotency_key="reply_1",
            metadata={"message_id": "retry_msg_1"},
        ),
        goal_id="goal_1",
        wake_reason=WakeReason.EVENT_FIRED,
    )

    assert result.snapshot is snapshot
    assert result.event_type == "continuation_requested"
    assert result.duplicate is True
    assert result.should_run_follow_up is True
    assert result.summary == "Stored reply summary"
    assert result.source_event_id == "stored_reply_1"
    assert result.actor_type == "workflow"
    assert result.actor_id == "stored_run_1"
    assert result.metadata == {"message_id": "stored_msg_1"}
    assert result.continuation_status == "completed"
    assert summary_refresh_calls == [
        {
            "conversation_id": "conv_1",
            "goal_id": "goal_1",
            "status": "waiting",
            "version": 3,
            "event_sequence": 8,
            "now": _now(),
        }
    ]
    assert session.committed is True
    assert notifications == [("conv_1", True)]


async def test_record_continuation_request_and_enqueue_follow_up_commits_after_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_jobs

    session = _Session()
    db_session = session
    call_order: list[str] = []
    record = GoalContinuationRequestRecord(
        snapshot=GoalSnapshot(goal=_goal().model_copy(update={"status": "waiting", "created_by_user_id": "user_1"})),
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        event_type="continuation_requested",
        actor_type="workflow",
        actor_id="workflow_run_1",
        continuation_status="active",
    )

    async def _get_database() -> _Db:
        return _Db(session)

    async def _record_in_session(_session: _Session, **_kwargs: Any) -> object:
        assert _session is db_session
        call_order.append("record")
        return goal_service_module._GoalContinuationRequestMutation(record=record)

    async def _enqueue(
        record_arg: GoalContinuationRequestRecord,
        *,
        session: _Session,
        user_id: str,
    ) -> str:
        assert record_arg is record
        assert session is db_session
        assert user_id == "user_1"
        call_order.append("enqueue")
        return "goal_continuation_job_1"

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(GoalService, "_record_continuation_request_in_session", staticmethod(_record_in_session))
    monkeypatch.setattr(goal_continuation_jobs, "enqueue_goal_continuation_follow_up", _enqueue)

    result = await GoalService.record_continuation_request_and_enqueue_follow_up(
        "gcont_1",
        GoalContinuationRequest(idempotency_key="reply_1"),
        feature_enabled=True,
        goal_id="goal_1",
        wake_reason=WakeReason.EVENT_FIRED,
    )

    assert result is record
    assert call_order == ["record", "enqueue"]
    assert session.committed is True


async def test_record_continuation_request_does_not_enqueue_when_feature_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_jobs

    session = _Session()
    record = GoalContinuationRequestRecord(
        snapshot=GoalSnapshot(goal=_goal().model_copy(update={"status": "waiting", "created_by_user_id": "user_1"})),
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        event_type="continuation_ignored",
        actor_type="workflow",
        actor_id="workflow_run_1",
        continuation_status="active",
    )

    async def _get_database() -> _Db:
        return _Db(session)

    async def _record_in_session(_session: _Session, **_kwargs: Any) -> object:
        return goal_service_module._GoalContinuationRequestMutation(record=record)

    enqueue = AsyncMock()
    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(GoalService, "_record_continuation_request_in_session", staticmethod(_record_in_session))
    monkeypatch.setattr(goal_continuation_jobs, "enqueue_goal_continuation_follow_up", enqueue)

    result = await GoalService.record_continuation_request_and_enqueue_follow_up(
        "gcont_1",
        GoalContinuationRequest(idempotency_key="reply_1"),
        feature_enabled=False,
        goal_id="goal_1",
        wake_reason=WakeReason.EVENT_FIRED,
    )

    assert result is record
    assert session.committed is True
    enqueue.assert_not_awaited()


async def test_record_continuation_request_and_enqueue_follow_up_does_not_commit_without_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_jobs

    session = _Session()
    db_session = session
    record = GoalContinuationRequestRecord(
        snapshot=GoalSnapshot(goal=_goal().model_copy(update={"status": "waiting", "created_by_user_id": "user_1"})),
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        event_type="continuation_requested",
        actor_type="workflow",
        actor_id="workflow_run_1",
        source_event_id="reply_1",
        continuation_status="active",
    )
    notifications: list[str] = []

    async def _get_database() -> _Db:
        return _Db(session)

    async def _record_in_session(_session: _Session, **_kwargs: Any) -> object:
        assert _session is db_session
        return goal_service_module._GoalContinuationRequestMutation(record=record, event_sequence=11)

    async def _enqueue(*_args: object, **_kwargs: object) -> str:
        raise RuntimeError("queue offline")

    async def _notify(conversation_id: str) -> None:
        notifications.append(conversation_id)

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(goal_service_module, "notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(GoalService, "_record_continuation_request_in_session", staticmethod(_record_in_session))
    monkeypatch.setattr(goal_continuation_jobs, "enqueue_goal_continuation_follow_up", _enqueue)

    with pytest.raises(GoalContinuationFollowUpEnqueueError):
        await GoalService.record_continuation_request_and_enqueue_follow_up(
            "gcont_1",
            GoalContinuationRequest(idempotency_key="reply_1"),
            feature_enabled=True,
            goal_id="goal_1",
            wake_reason=WakeReason.EVENT_FIRED,
        )

    assert session.committed is False
    assert session.rolled_back is True
    assert notifications == []


async def test_record_continuation_request_and_enqueue_follow_up_requires_goal_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_continuation_jobs

    session = _Session()
    db_session = session
    record = GoalContinuationRequestRecord(
        snapshot=_snapshot(status="waiting"),
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        event_type="continuation_requested",
        actor_type="workflow",
        actor_id="workflow_run_1",
        continuation_status="active",
    )
    enqueue_called = False

    async def _get_database() -> _Db:
        return _Db(session)

    async def _record_in_session(_session: _Session, **_kwargs: Any) -> object:
        assert _session is db_session
        return goal_service_module._GoalContinuationRequestMutation(record=record)

    async def _enqueue(*_args: object, **_kwargs: object) -> str:
        nonlocal enqueue_called
        enqueue_called = True
        return "goal_continuation_job_1"

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)
    monkeypatch.setattr(GoalService, "_record_continuation_request_in_session", staticmethod(_record_in_session))
    monkeypatch.setattr(goal_continuation_jobs, "enqueue_goal_continuation_follow_up", _enqueue)

    with pytest.raises(GoalServiceError, match="requires a goal owner"):
        await GoalService.record_continuation_request_and_enqueue_follow_up(
            "gcont_1",
            GoalContinuationRequest(idempotency_key="reply_1"),
            feature_enabled=True,
            goal_id="goal_1",
            wake_reason=WakeReason.EVENT_FIRED,
        )

    assert enqueue_called is False
    assert session.committed is False
    assert session.rolled_back is True


def test_continuation_request_record_does_not_auto_continue_blocked_goal() -> None:
    record = GoalContinuationRequestRecord(
        snapshot=_snapshot(status="blocked"),
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        event_type="continuation_requested",
        actor_type="workflow",
        actor_id="workflow_run_1",
    )

    assert record.should_run_follow_up is False


class _ContinuationLookupSession(_Session):
    def __init__(self, row: dict[str, Any] | None) -> None:
        super().__init__()
        self.row = row
        self.sql: str | None = None
        self.params: dict[str, Any] | None = None

    async def execute(self, statement: Any, params: dict[str, Any]) -> _MappingResult:
        self.sql = str(statement)
        self.params = dict(params)
        return _MappingResult(self.row)


async def test_fetch_continuation_for_update_locks_callback_row() -> None:
    session = _ContinuationLookupSession(_continuation().model_dump())

    result = await GoalService._fetch_continuation_for_update(session, "gcont_1")

    assert result.id == "gcont_1"
    assert session.sql is not None
    assert "FROM goal_continuations" in session.sql
    assert "WHERE id = :continuation_id" in session.sql
    assert "FOR UPDATE" in session.sql
    assert session.params == {"continuation_id": "gcont_1"}


class _AppendEventResult:
    def __init__(self, value: int | None) -> None:
        self._value = value

    def scalar_one_or_none(self) -> int | None:
        return self._value


class _AppendEventSession:
    def __init__(self, result_value: int | None) -> None:
        self.result_value = result_value
        self.statement: Any | None = None
        self.sql: str | None = None
        self.params: dict[str, Any] | None = None

    async def execute(self, statement: Any, params: dict[str, Any]) -> _AppendEventResult:
        self.statement = statement
        self.sql = str(statement)
        self.params = dict(params)
        return _AppendEventResult(self.result_value)


async def test_append_event_uses_stable_idempotency_key_and_rejects_conflicts() -> None:
    session = _AppendEventSession(result_value=None)
    evidence = [
        GoalEvidence(
            source_type="workflow_event",
            source_id="workflow_event_1",
            summary="The external callback reported success",
        )
    ]

    with pytest.raises(GoalServiceError, match="Could not append goal event"):
        await GoalService._append_event(
            session,
            event_type="checkpointed",
            goal_id="goal_1",
            conversation_id="conv_1",
            actor_type="workflow",
            actor_id="workflow_1",
            from_status="waiting",
            to_status="in_progress",
            from_version=4,
            to_version=5,
            source_event_id="api_event_1",
            idempotency_key="api_event_1",
            payload={"external_id": "journey_1"},
            evidence=evidence,
            now=_now(),
        )

    assert session.sql is not None
    assert "ON CONFLICT DO NOTHING" in session.sql
    assert "SELECT COALESCE(MAX(existing.sequence), 0) + 1" in session.sql
    assert "RETURNING sequence" in session.sql
    assert session.statement is not None
    assert session.statement._bindparams["goal_id"].type.length == 255
    assert session.params is not None
    assert session.params["id"].startswith("gevt_")
    assert session.params["source_event_id"] == "api_event_1"
    assert session.params["idempotency_key"] == "api_event_1"

    first_event_id = session.params["id"]
    second_session = _AppendEventSession(result_value=2)

    assert (
        await GoalService._append_event(
            second_session,
            event_type="checkpointed",
            goal_id="goal_1",
            conversation_id="conv_1",
            actor_type="workflow",
            actor_id="workflow_1",
            from_status="waiting",
            to_status="in_progress",
            from_version=4,
            to_version=5,
            source_event_id="api_event_1",
            idempotency_key="api_event_1",
            payload={"external_id": "journey_1"},
            evidence=evidence,
            now=_now(),
        )
        == 2
    )

    assert second_session.params is not None
    assert second_session.params["id"] == first_event_id


class _ListEventsResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def mappings(self) -> _ListEventsResult:
        return self

    def all(self) -> list[Any]:
        return self.rows

    def one_or_none(self) -> None:
        return None


class _ListEventsSession(_Session):
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        super().__init__()
        self.rows = rows or []
        self.sql: str | None = None
        self.params: dict[str, Any] | None = None

    async def execute(self, statement: Any, params: dict[str, Any]) -> _ListEventsResult:
        self.sql = str(statement)
        self.params = dict(params)
        return _ListEventsResult(self.rows)


async def test_list_events_uses_sequence_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _ListEventsSession()

    async def _get_database() -> _Db:
        return _Db(session)

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)

    assert await GoalService.list_events("goal_1", after_sequence=12, limit=20) == []
    assert session.sql is not None
    assert "sequence > :after_sequence" in session.sql
    assert "ORDER BY sequence ASC" in session.sql
    assert session.params == {"goal_id": "goal_1", "after_sequence": 12, "limit": 20}


async def test_list_recent_events_reads_latest_events_before_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {
            "id": f"gevt_{sequence}",
            "goal_id": "goal_1",
            "conversation_id": "conv_1",
            "sequence": sequence,
            "event_type": "checkpointed",
            "actor_type": "agent",
            "actor_id": "call_1",
            "payload": {},
            "evidence": [],
            "created_at": _now(),
        }
        for sequence in (40, 39, 38)
    ]
    session = _ListEventsSession(rows)

    async def _get_database() -> _Db:
        return _Db(session)

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)

    events = await GoalService.list_recent_events("goal_1", before_sequence=41, limit=101)

    assert [event.sequence for event in events] == [38, 39, 40]
    assert session.sql is not None
    assert "sequence < :before_sequence" in session.sql
    assert "ORDER BY sequence DESC" in session.sql
    assert session.params == {"goal_id": "goal_1", "before_sequence": 41, "limit": 101}


async def test_get_next_status_event_reads_first_newer_status(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _ListEventsSession()

    async def _get_database() -> _Db:
        return _Db(session)

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)

    assert await GoalService.get_next_status_event("goal_1", after_sequence=40) is None
    assert session.sql is not None
    assert "sequence > :after_sequence" in session.sql
    assert "to_status IS NOT NULL" in session.sql
    assert "ORDER BY sequence ASC" in session.sql
    assert "LIMIT 1" in session.sql
    assert session.params == {"goal_id": "goal_1", "after_sequence": 40}


async def test_list_events_after_version_reads_versioned_events(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _ListEventsSession()

    async def _get_database() -> _Db:
        return _Db(session)

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)

    assert await GoalService.list_events_after_version("goal_1", after_version=12) == []
    assert session.sql is not None
    assert "to_version > :after_version" in session.sql
    assert "ORDER BY sequence ASC" in session.sql
    assert "LIMIT" not in session.sql
    assert session.params == {"goal_id": "goal_1", "after_version": 12}


class _ScalarResult:
    def __init__(self, value: object | None) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object | None:
        return self._value

    def scalar_one(self) -> object:
        return self._value


class _ScalarSession(_Session):
    def __init__(self, value: object | None) -> None:
        super().__init__()
        self.value = value
        self.sql: str | None = None
        self.params: dict[str, Any] | None = None

    async def execute(self, statement: Any, params: dict[str, Any]) -> _ScalarResult:
        self.sql = str(statement)
        self.params = dict(params)
        return _ScalarResult(self.value)


async def test_has_event_idempotency_key_reads_committed_goal_event(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _ScalarSession(value=1)

    async def _get_database() -> _Db:
        return _Db(session)

    monkeypatch.setattr(goal_service_module, "get_database", _get_database)

    assert await GoalService.has_event_idempotency_key("goal_1", "goal_turn_1") is True
    assert session.sql is not None
    assert "FROM goal_events" in session.sql
    assert "idempotency_key = :idempotency_key" in session.sql
    assert session.params == {"goal_id": "goal_1", "idempotency_key": "goal_turn_1"}


class _UpdateGoalResult:
    def __init__(self, row: dict[str, Any]) -> None:
        self._row = row

    def mappings(self) -> _UpdateGoalResult:
        return self

    def one(self) -> dict[str, Any]:
        return self._row


class _UpdateGoalSession:
    def __init__(self, row: dict[str, Any]) -> None:
        self.row = row
        self.sql: str | None = None
        self.params: dict[str, Any] | None = None

    async def execute(self, _statement: Any, params: dict[str, Any]) -> _UpdateGoalResult:
        self.sql = str(_statement)
        self.params = dict(params)
        return _UpdateGoalResult(self.row)


async def test_update_goal_run_rejects_journal_metadata_before_db() -> None:
    session = _UpdateGoalSession({})

    with pytest.raises(
        GoalServiceError,
        match="checkpoint metadata cannot include reserved key 'goal_journal'",
    ):
        await GoalService._update_goal_run(
            session,
            goal=_goal(version=3),
            status="in_progress",
            version=4,
            summary="Checkpoint",
            status_message=None,
            metadata={GOAL_JOURNAL_METADATA_KEY: "Bypass the journal tool."},
            now=_now(),
        )

    assert session.sql is None


async def test_update_goal_run_persists_current_status_message() -> None:
    row = {
        "id": "goal_1",
        "conversation_id": "conv_1",
        "objective": "Finish the rollout",
        "status": "blocked",
        "version": 4,
        "created_by_user_id": None,
        "current_summary": "Waiting on approval",
        "current_status_message": "Need approval before continuing",
        "extra_metadata": {},
        "created_at": _now(),
        "updated_at": _now(),
        "completed_at": None,
        "cancelled_at": None,
    }
    session = _UpdateGoalSession(row)

    updated = await GoalService._update_goal_run(
        session,
        goal=_goal(version=3),
        status="blocked",
        version=4,
        summary="Waiting on approval",
        status_message="Need approval before continuing",
        metadata={},
        now=_now(),
    )

    assert session.params is not None
    assert session.params["current_status_message"] == "Need approval before continuing"
    assert updated.current_status_message == "Need approval before continuing"


async def test_update_goal_run_sets_terminal_timestamps_without_status_sql_case() -> None:
    now = _now()
    row = {
        "id": "goal_1",
        "conversation_id": "conv_1",
        "objective": "Finish the rollout",
        "status": "completed",
        "version": 4,
        "created_by_user_id": None,
        "current_summary": "Done",
        "current_status_message": None,
        "extra_metadata": {},
        "created_at": now,
        "updated_at": now,
        "completed_at": now,
        "cancelled_at": None,
    }
    session = _UpdateGoalSession(row)

    updated = await GoalService._update_goal_run(
        session,
        goal=_goal(version=3),
        status="completed",
        version=4,
        summary="Done",
        status_message=None,
        metadata={},
        now=now,
    )

    assert session.sql is not None
    assert "CASE WHEN :status" not in session.sql
    assert session.params is not None
    assert session.params["completed_at"] == now
    assert session.params["cancelled_at"] is None
    assert updated.completed_at == now


async def test_update_goal_run_preserves_current_summary_when_summary_is_absent() -> None:
    row = {
        "id": "goal_1",
        "conversation_id": "conv_1",
        "objective": "Finish the rollout",
        "status": "in_progress",
        "version": 5,
        "created_by_user_id": None,
        "current_summary": "Waiting on approval",
        "current_status_message": None,
        "extra_metadata": {},
        "created_at": _now(),
        "updated_at": _now(),
        "completed_at": None,
        "cancelled_at": None,
    }
    session = _UpdateGoalSession(row)

    updated = await GoalService._update_goal_run(
        session,
        goal=_goal(version=4).model_copy(update={"current_summary": "Waiting on approval"}),
        status="in_progress",
        version=5,
        summary=None,
        status_message=None,
        metadata={},
        now=_now(),
    )

    assert session.sql is not None
    assert "current_summary = COALESCE(:current_summary, current_summary)" in session.sql
    assert session.params is not None
    assert session.params["current_summary"] is None
    assert updated.current_summary == "Waiting on approval"


class _MarkerProjectionResult:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _MarkerProjectionSession:
    def __init__(self, *, rowcount: int = 1) -> None:
        self.executes: list[tuple[str, dict[str, Any]]] = []
        self.rowcount = rowcount

    async def execute(self, statement: Any, params: dict[str, Any]) -> _MarkerProjectionResult:
        self.executes.append((str(statement), dict(params)))
        return _MarkerProjectionResult(self.rowcount)


async def test_refresh_terminal_conversation_goal_summary_preserves_newer_open_goal() -> None:
    session = _MarkerProjectionSession()

    await GoalService._refresh_conversation_goal_summary(
        session,
        conversation_id="conv_1",
        goal_id="goal_old",
        status="completed",
        version=7,
        event_sequence=12,
        now=_now(),
    )

    assert len(session.executes) == 1
    sql, params = session.executes[0]
    assert "CASE" in sql
    assert "->>'active_goal_id'" in sql
    assert "= CAST(:goal_id AS text)" in sql
    assert "ELSE COALESCE(extra_metadata::jsonb" in sql
    assert params == {
        "conversation_id": "conv_1",
        "goal_id": "goal_old",
        "status": "completed",
        "version": 7,
        "event_sequence": 12,
        "updated_at": _now(),
    }


async def test_refresh_archived_conversation_goal_summary_clears_goal_fields() -> None:
    session = _MarkerProjectionSession()

    await GoalService._refresh_conversation_goal_summary(
        session,
        conversation_id="conv_1",
        goal_id="goal_1",
        status="in_progress",
        version=4,
        event_sequence=8,
        now=_now(),
        remember_as_last=False,
    )

    sql, params = session.executes[0]
    assert "jsonb_build_object" not in sql
    assert "active_goal_id" in sql
    assert "last_goal_id" in sql
    assert params == {
        "conversation_id": "conv_1",
        "goal_id": "goal_1",
        "status": "in_progress",
        "version": 4,
        "event_sequence": 8,
        "updated_at": _now(),
    }


async def test_refresh_conversation_goal_summary_raises_when_conversation_is_missing() -> None:
    session = _MarkerProjectionSession(rowcount=0)

    with pytest.raises(GoalServiceError, match="Conversation conv_missing not found"):
        await GoalService._refresh_conversation_goal_summary(
            session,
            conversation_id="conv_missing",
            goal_id="goal_1",
            status="in_progress",
            version=4,
            event_sequence=8,
            now=_now(),
        )


def test_continuation_request_ignores_paused_and_archived_goals() -> None:
    payload = GoalContinuationRequest(actor_type="workflow", idempotency_key="reply_1")

    assert continuation_wake_event_type(
        goal=_goal().model_copy(update={"status": "paused"}),
        continuation=_continuation(),
        payload=payload,
        reason=WakeReason.EVENT_FIRED,
        feature_enabled=True,
    ) == ("continuation_ignored", "goal_is_paused")

    assert continuation_wake_event_type(
        goal=_goal().model_copy(update={"archived_at": _now()}),
        continuation=_continuation(),
        payload=payload,
        reason=WakeReason.EVENT_FIRED,
        feature_enabled=True,
    ) == ("continuation_ignored", "goal_is_archived")


def test_continuation_request_ignores_callback_when_goal_feature_is_disabled() -> None:
    assert continuation_wake_event_type(
        goal=_goal().model_copy(update={"status": "waiting"}),
        continuation=_continuation(),
        payload=GoalContinuationRequest(actor_type="workflow", actor_id="run_1", idempotency_key="reply_1"),
        reason=WakeReason.EVENT_FIRED,
        feature_enabled=False,
    ) == ("continuation_ignored", "feature_disabled")


def test_goal_from_row_maps_archived_at() -> None:
    goal = GoalService._goal_from_row(
        {
            "id": "goal_1",
            "conversation_id": "conv_1",
            "objective": "Finish the rollout",
            "status": "paused",
            "version": 4,
            "created_by_user_id": None,
            "current_summary": None,
            "current_status_message": "Paused by user.",
            "extra_metadata": {},
            "created_at": _now(),
            "updated_at": _now(),
            "completed_at": None,
            "cancelled_at": None,
            "archived_at": _now(),
        }
    )

    assert goal.archived_at == _now()


@pytest.mark.parametrize(
    ("status", "marker_kind", "expected_kind"),
    [
        ("waiting", "needs_reply", "needs_reply"),
        ("blocked", None, "needs_review"),
    ],
)
async def test_project_goal_attention_marker_uses_conversation_marker_surface(
    status: str,
    marker_kind: str | None,
    expected_kind: str,
) -> None:
    session = _MarkerProjectionSession()
    goal = _goal(version=4).model_copy(
        update={
            "status": status,
            "current_status_message": "Needs human attention",
            "current_summary": "Waiting before the next step",
        }
    )

    await GoalService._project_goal_attention_marker(session, goal=goal, marker_kind=marker_kind, now=_now())

    assert len(session.executes) == 1
    sql, params = session.executes[0]
    assert "INSERT INTO conversation_markers" in sql
    assert "ON CONFLICT (id) DO UPDATE" in sql
    assert "user_id = NULL" in sql
    assert params["marker_id"] == goal_attention_marker_id("goal_1")
    assert params["kind"] == expected_kind
    assert params["source_type"] == "goal"
    assert params["goal_id"] == "goal_1"
    assert "severity" not in sql
    assert "severity" not in params
    marker_value = json.loads(params["value_json"])
    assert marker_value == {
        "goal_id": "goal_1",
        "status": status,
        "status_message": "Needs human attention",
        "version": 4,
    }


async def test_project_goal_attention_marker_uses_explicit_conversation_marker_kind() -> None:
    session = _MarkerProjectionSession()
    goal = _goal(version=4).model_copy(
        update={
            "status": "waiting",
            "current_status_message": "Approval required before continuing",
        }
    )

    await GoalService._project_goal_attention_marker(session, goal=goal, marker_kind="needs_approval", now=_now())

    _sql, params = session.executes[0]
    assert params["kind"] == "needs_approval"


def test_goal_attention_marker_projection_uses_default_reply_marker_for_ask_user() -> None:
    checkpoint = GoalCheckpoint(
        expected_version=1,
        outcome="ask_user",
        actor_type="agent",
        status_message="Need a decision before continuing",
    )

    assert goal_user_attention_marker_kind(checkpoint) == "needs_reply"


def test_goal_attention_marker_projection_uses_explicit_marker_kind() -> None:
    checkpoint = GoalCheckpoint(
        expected_version=1,
        outcome="ask_user",
        actor_type="agent",
        status_message="Need a decision before continuing",
        attention_marker_kind="needs_review",
    )

    assert goal_user_attention_marker_kind(checkpoint) == "needs_review"


async def test_project_goal_attention_marker_resolves_marker_for_non_attention_state() -> None:
    session = _MarkerProjectionSession()
    goal = _goal(version=4).model_copy(
        update={
            "status": "waiting",
            "current_status_message": "Waiting on webhook reply",
        }
    )

    await GoalService._project_goal_attention_marker(session, goal=goal, now=_now())

    assert len(session.executes) == 1
    sql, params = session.executes[0]
    assert "UPDATE conversation_markers" in sql
    assert "state = 'resolved'" in sql
    assert params == {
        "marker_id": goal_attention_marker_id("goal_1"),
        "conversation_id": "conv_1",
        "source_type": "goal",
        "goal_id": "goal_1",
        "reminder_metadata_key": "attention_reminders",
        "updated_at": _now(),
    }


async def test_project_goal_attention_marker_can_preserve_absent_projection() -> None:
    session = _MarkerProjectionSession()
    goal = _goal(version=4).model_copy(
        update={
            "status": "waiting",
            "current_status_message": "Waiting on webhook reply",
        }
    )

    await GoalService._project_goal_attention_marker(
        session,
        goal=goal,
        now=_now(),
        resolve_when_absent=False,
    )

    assert session.executes == []


def test_goal_attention_marker_projection_ignores_background_progress_states() -> None:
    for status in ("in_progress", "waiting", "completed", "cancelled"):
        goal = _goal().model_copy(update={"status": status})
        assert goal_attention_marker_kind(goal) is None


def test_goal_attention_marker_projection_ignores_archived_blocked_goal() -> None:
    goal = _goal().model_copy(update={"status": "blocked", "archived_at": _now()})

    assert goal_attention_marker_kind(goal) is None
