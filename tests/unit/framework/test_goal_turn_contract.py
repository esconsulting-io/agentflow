from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config.settings import GOAL_TIMED_CONTINUATION_STALE_GRACE_SECONDS
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.services.goal_system_recheck_jobs import enqueue_goal_system_recheck
from framework.services.goal_turn_contract import (
    SYSTEM_RECHECK_SUMMARY,
    DeclarationResult,
    enforce_goal_turn_contract,
    goal_turn_is_declared,
)
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_GOAL_ID = RealTestDataFactory.create_unique_id("goal")
_CONVERSATION_ID = RealTestDataFactory.create_unique_id("conversation")
_OWNER_USER_ID = RealTestDataFactory.create_unique_id("owner")
_ROOT_CALL_ID = RealTestDataFactory.create_unique_id("root")
_CONTINUATION_ID = RealTestDataFactory.create_unique_id("continuation")
_JOB_ID = RealTestDataFactory.create_unique_id("job")
_ARTIFACT_ID = RealTestDataFactory.create_unique_id("artifact")
_TENANT_ID = RealTestDataFactory.create_unique_id("tenant")
_IDEMPOTENCY_KEY = f"goal_system_recheck:{_GOAL_ID}:{_ROOT_CALL_ID}"


def _snapshot(
    status: str = "in_progress",
    *,
    extra_metadata: dict[str, object] | None = None,
) -> GoalSnapshot:
    now = datetime(2030, 7, 28, 12, 0, 0)
    return GoalSnapshot(
        goal=GoalRunData(
            id=_GOAL_ID,
            conversation_id=_CONVERSATION_ID,
            objective="Prepare the launch",
            status=status,
            version=3,
            created_by_user_id=_OWNER_USER_ID,
            extra_metadata=extra_metadata or {},
            created_at=now,
            updated_at=now,
        )
    )


@pytest.mark.parametrize("status", ["paused", "completed", "cancelled", "blocked"])
async def test_non_runnable_goal_states_are_declared(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    from framework.services import goal_turn_contract

    monkeypatch.setattr(goal_turn_contract.GoalService, "get_goal", AsyncMock(return_value=_snapshot(status)))

    result = await goal_turn_is_declared(_GOAL_ID)

    assert result.declared is True
    assert result.reason == f"goal_status:{status}"


@pytest.mark.parametrize(
    ("continuations", "marker", "metadata", "reason"),
    [
        ([SimpleNamespace(status="active")], None, {}, "active_continuation"),
        ([], SimpleNamespace(state="active"), {}, "attention_marker"),
        (
            [],
            None,
            {
                "waiting_on_artifact": {
                    "artifact_id": _ARTIFACT_ID,
                    "artifact_type": "email_draft",
                    "summary": "Review the draft",
                    "goal_version": 2,
                }
            },
            "artifact_wait",
        ),
    ],
)
async def test_active_goal_declarations_are_read_from_durable_state(
    monkeypatch: pytest.MonkeyPatch,
    continuations: list[SimpleNamespace],
    marker: SimpleNamespace | None,
    metadata: dict[str, object],
    reason: str,
) -> None:
    from framework.services import goal_turn_contract

    monkeypatch.setattr(
        goal_turn_contract.GoalService,
        "get_goal",
        AsyncMock(
            return_value=_snapshot(
                status="waiting" if reason == "artifact_wait" else "in_progress",
                extra_metadata=metadata,
            )
        ),
    )
    monkeypatch.setattr(
        goal_turn_contract.GoalService,
        "list_continuations",
        AsyncMock(return_value=continuations),
    )
    monkeypatch.setattr(goal_turn_contract.ConversationService, "get_marker", AsyncMock(return_value=marker))

    result = await goal_turn_is_declared(_GOAL_ID)

    assert result.declared is True
    assert result.reason == reason


@pytest.mark.parametrize("status", ["in_progress", "waiting"])
async def test_goal_without_future_owner_is_undeclared(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    from framework.services import goal_turn_contract

    monkeypatch.setattr(goal_turn_contract.GoalService, "get_goal", AsyncMock(return_value=_snapshot(status)))
    monkeypatch.setattr(goal_turn_contract.GoalService, "list_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(goal_turn_contract.ConversationService, "get_marker", AsyncMock(return_value=None))

    result = await goal_turn_is_declared(_GOAL_ID)

    assert result.declared is False
    assert result.reason == "undeclared"


async def test_undeclared_turn_creates_a_delayed_system_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_turn_contract

    now = datetime(2030, 7, 28, 12, 0, 0)
    current = _snapshot()
    parked = _snapshot(status="waiting")
    create_continuation = AsyncMock(return_value=SimpleNamespace(id=_CONTINUATION_ID))
    record_checkpoint = AsyncMock(return_value=parked)
    enqueue = AsyncMock(return_value=_JOB_ID)
    monkeypatch.setattr(
        goal_turn_contract,
        "goal_turn_is_declared",
        AsyncMock(return_value=DeclarationResult(False, "undeclared", current)),
    )
    monkeypatch.setattr(goal_turn_contract.GoalService, "create_continuation", create_continuation)
    monkeypatch.setattr(goal_turn_contract.GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(goal_turn_contract, "enqueue_goal_system_recheck", enqueue)
    monkeypatch.setattr(goal_turn_contract, "utc_now_naive", lambda: now)

    result = await enforce_goal_turn_contract(_GOAL_ID, _ROOT_CALL_ID)

    assert result is parked
    continuation = create_continuation.await_args.args[0]
    assert continuation.wait_kind == "system_recheck"
    assert continuation.summary == SYSTEM_RECHECK_SUMMARY
    assert continuation.expected_fire_at == now + timedelta(hours=1)
    assert continuation.health_check_at == continuation.expected_fire_at + timedelta(
        seconds=GOAL_TIMED_CONTINUATION_STALE_GRACE_SECONDS
    )
    assert continuation.idempotency_key == _IDEMPOTENCY_KEY
    checkpoint = record_checkpoint.await_args.args[1]
    assert checkpoint.outcome == "wait"
    assert checkpoint.actor_type == "system"
    assert checkpoint.actor_id == "turn_contract"
    assert checkpoint.status_message == "No next step was declared, so I've scheduled a re-check."
    assert checkpoint.idempotency_key == f"{_IDEMPOTENCY_KEY}:checkpoint"
    enqueue.assert_awaited_once_with(
        goal_id=_GOAL_ID,
        conversation_id=_CONVERSATION_ID,
        continuation_id=_CONTINUATION_ID,
        root_call_id=_ROOT_CALL_ID,
        user_id=_OWNER_USER_ID,
        run_after=now + timedelta(hours=1),
    )


async def test_failed_system_recheck_setup_closes_its_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_turn_contract

    current = _snapshot()
    continuation = SimpleNamespace(id=_CONTINUATION_ID)
    close_continuation = AsyncMock()
    monkeypatch.setattr(
        goal_turn_contract,
        "goal_turn_is_declared",
        AsyncMock(return_value=DeclarationResult(False, "undeclared", current)),
    )
    monkeypatch.setattr(
        goal_turn_contract.GoalService,
        "create_continuation",
        AsyncMock(return_value=continuation),
    )
    monkeypatch.setattr(
        goal_turn_contract,
        "enqueue_goal_system_recheck",
        AsyncMock(side_effect=RuntimeError("database unavailable")),
    )
    monkeypatch.setattr(goal_turn_contract.GoalService, "close_continuation", close_continuation)

    with pytest.raises(RuntimeError, match="database unavailable"):
        await enforce_goal_turn_contract(_GOAL_ID, _ROOT_CALL_ID)

    close_continuation.assert_awaited_once_with(_CONTINUATION_ID, status="failed")


async def test_failed_system_recheck_checkpoint_cancels_job_and_closes_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_turn_contract

    current = _snapshot()
    close_continuation = AsyncMock()
    mark_cancelled = AsyncMock()
    monkeypatch.setattr(
        goal_turn_contract,
        "goal_turn_is_declared",
        AsyncMock(return_value=DeclarationResult(False, "undeclared", current)),
    )
    monkeypatch.setattr(
        goal_turn_contract.GoalService,
        "create_continuation",
        AsyncMock(return_value=SimpleNamespace(id=_CONTINUATION_ID)),
    )
    monkeypatch.setattr(
        goal_turn_contract,
        "enqueue_goal_system_recheck",
        AsyncMock(return_value=_JOB_ID),
    )
    monkeypatch.setattr(
        goal_turn_contract.GoalService,
        "record_checkpoint",
        AsyncMock(side_effect=RuntimeError("version changed")),
    )
    monkeypatch.setattr(goal_turn_contract.GoalService, "close_continuation", close_continuation)
    monkeypatch.setattr(goal_turn_contract, "mark_cancelled", mark_cancelled)

    with pytest.raises(RuntimeError, match="version changed"):
        await enforce_goal_turn_contract(_GOAL_ID, _ROOT_CALL_ID)

    mark_cancelled.assert_awaited_once_with(
        _JOB_ID,
        "Goal turn contract setup failed before checkpoint",
    )
    close_continuation.assert_awaited_once_with(_CONTINUATION_ID, status="failed")


async def test_system_recheck_job_persists_exact_idempotency_and_due_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_system_recheck_jobs

    create_job = AsyncMock()
    run_after = datetime(2030, 7, 28, 13, 0, 0)
    monkeypatch.setattr(goal_system_recheck_jobs, "create_job", create_job)
    monkeypatch.setattr(goal_system_recheck_jobs, "get_current_tenant", lambda: _TENANT_ID)

    await enqueue_goal_system_recheck(
        goal_id=_GOAL_ID,
        conversation_id=_CONVERSATION_ID,
        continuation_id=_CONTINUATION_ID,
        root_call_id=_ROOT_CALL_ID,
        user_id=_OWNER_USER_ID,
        run_after=run_after,
    )

    _, user_id, items, metadata = create_job.await_args.args
    assert user_id == _OWNER_USER_ID
    assert items == []
    assert metadata.idempotency_key == _IDEMPOTENCY_KEY
    assert metadata.config["idempotency_key"] == metadata.idempotency_key
    assert create_job.await_args.kwargs["run_after"].isoformat() == "2030-07-28T13:00:00+00:00"
