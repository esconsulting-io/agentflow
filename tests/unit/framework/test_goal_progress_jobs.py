from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from agentflow_core.agents import goal_progress_follow_up
from agentflow_core.batch import goal_progress_jobs, internal_wake_jobs
from agentflow_core.evals.context import active_eval_environment, eval_environment_scope
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.models import GoalRunData, GoalSnapshot
from agentflow_core.workers import agent_jobs as processor
from tests.fixtures.batch_jobs import make_batch_job_ownership
from tests.fixtures.internal_wake_jobs import internal_wake_backend  # noqa: F401
from tests.fixtures.principals import set_full_context_fixture
from tests.utils.real_data_factory import RealTestDataFactory

_CONVERSATION_ID = RealTestDataFactory.create_unique_id("conversation")
_GOAL_ID = RealTestDataFactory.create_unique_id("goal")
_JOB_ID = RealTestDataFactory.create_unique_id("job")
_OWNER_USER_ID = RealTestDataFactory.create_unique_id("owner")
_USER_ID = RealTestDataFactory.create_unique_id("user")


def _snapshot() -> GoalSnapshot:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return GoalSnapshot(
        goal=GoalRunData(
            id=_GOAL_ID,
            conversation_id=_CONVERSATION_ID,
            objective="Finish the rollout",
            status="in_progress",
            version=4,
            created_by_user_id=_OWNER_USER_ID,
            created_at=now,
            updated_at=now,
        )
    )


async def test_enqueue_goal_progress_follow_up_creates_one_versioned_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_job = AsyncMock(return_value=None)
    logger = Mock()

    monkeypatch.setattr(goal_progress_jobs, "create_job", create_job)
    monkeypatch.setattr(goal_progress_jobs, "get_current_tenant", lambda: "tenant_a")
    monkeypatch.setattr(goal_progress_jobs, "logger", logger)
    set_full_context_fixture(None, "tenant_a", _USER_ID)

    job_id = await goal_progress_jobs.enqueue_goal_progress_follow_up(
        snapshot=_snapshot(),
        reason_key="resumed",
        run_user_id=_USER_ID,
    )

    assert job_id == goal_progress_jobs.goal_progress_follow_up_job_id(
        goal_id=_GOAL_ID,
        version=4,
        reason_key="resumed",
    )
    create_job.assert_awaited_once()
    assert create_job.await_args.args[0:3] == (job_id, _USER_ID, [])
    metadata = create_job.await_args.args[3]
    assert metadata.operation == goal_progress_jobs.GOAL_PROGRESS_FOLLOW_UP_OPERATION
    assert metadata.config == {
        "background_auth_mode": "internal_proxy",
        "conversation_id": _CONVERSATION_ID,
        "goal_id": _GOAL_ID,
        "goal_version": 4,
        "reason_key": "resumed",
    }
    logger.info.assert_called_once_with(
        "Goal progress follow-up job enqueued",
        event="goal_progress_follow_up_job_enqueued",
        data={
            "job_id": job_id,
            "conversation_id": _CONVERSATION_ID,
            "goal_id": _GOAL_ID,
            "goal_version": 4,
            "reason_key": "resumed",
            "tenant_id": "tenant_a",
            "user_id": _USER_ID,
        },
    )


@pytest.mark.parametrize(
    ("reason_key", "wake_reason", "wake_payload"),
    [("resumed", "timer_fired", {}), (" resumed ", None, None)],
)
async def test_progress_job_refuses_poisoned_wake_before_durable_admission(
    monkeypatch, reason_key, wake_reason, wake_payload
):
    create_job = AsyncMock()
    monkeypatch.setattr(goal_progress_jobs, "create_job", create_job)
    monkeypatch.setattr(goal_progress_jobs, "get_current_tenant", lambda: "tenant_a")
    set_full_context_fixture(None, "tenant_a", _USER_ID)
    with pytest.raises(ValueError):
        await goal_progress_jobs.enqueue_goal_progress_follow_up(
            snapshot=_snapshot(),
            reason_key=reason_key,
            run_user_id=_USER_ID,
            wake_reason=wake_reason,
            wake_payload=wake_payload,
        )
    create_job.assert_not_awaited()


@pytest.mark.usefixtures("internal_wake_backend")
async def test_eval_goal_progress_job_preserves_eval_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_job = AsyncMock(return_value=None)
    monkeypatch.setattr(goal_progress_jobs, "create_job", create_job)
    monkeypatch.setattr(goal_progress_jobs, "get_current_tenant", lambda: "tenant_a")
    set_full_context_fixture(None, "tenant_a", _USER_ID)

    with eval_environment_scope("generic"):
        await goal_progress_jobs.enqueue_goal_progress_follow_up(
            snapshot=_snapshot(),
            reason_key="reopened",
            run_user_id=_USER_ID,
        )

    metadata = create_job.await_args.args[3]
    assert metadata.config["eval_environment"] == "generic"

    async def _run_progress(
        snapshot: GoalSnapshot,
        *,
        reason_key: str,
        run_user_id: str,
    ) -> GoalSnapshot:
        assert active_eval_environment() == "generic"
        assert reason_key == "reopened"
        assert run_user_id == _USER_ID
        return snapshot

    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(processor, "verify_conversation_access", AsyncMock(return_value=True))
    monkeypatch.setattr(internal_wake_jobs, "save_results", AsyncMock())
    monkeypatch.setattr(internal_wake_jobs, "mark_completed", AsyncMock())
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", AsyncMock())
    monkeypatch.setattr(GoalService, "get_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", _run_progress)

    await processor.process_goal_progress_follow_up_job(
        tenant_id="tenant_a",
        job_id=_JOB_ID,
        goal_id=_GOAL_ID,
        goal_version=4,
        reason_key="reopened",
        user_id=_USER_ID,
        eval_environment=metadata.config["eval_environment"],
    )

    assert active_eval_environment() is None


@pytest.mark.usefixtures("internal_wake_backend")
async def test_process_goal_progress_follow_up_job_runs_reassessment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _snapshot()
    run_progress = AsyncMock(return_value=snapshot)
    save_results = AsyncMock()
    mark_completed = AsyncMock(return_value=True)
    mark_failed = AsyncMock(return_value=True)

    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(processor, "verify_conversation_access", AsyncMock(return_value=True))
    monkeypatch.setattr(internal_wake_jobs, "save_results", save_results)
    monkeypatch.setattr(internal_wake_jobs, "mark_completed", mark_completed)
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", mark_failed)
    monkeypatch.setattr(GoalService, "get_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", run_progress)

    await processor.process_goal_progress_follow_up_job(
        tenant_id="tenant_a",
        job_id=_JOB_ID,
        goal_id=_GOAL_ID,
        goal_version=4,
        reason_key="reopened",
        user_id=_USER_ID,
    )

    run_progress.assert_awaited_once_with(
        snapshot,
        reason_key="reopened",
        allow_waiting_start=False,
        run_user_id=_USER_ID,
        wake_reason=None,
        wake_payload=None,
    )
    save_results.assert_awaited_once()
    mark_completed.assert_awaited_once_with(make_batch_job_ownership(_JOB_ID))
    mark_failed.assert_not_awaited()


@pytest.mark.usefixtures("internal_wake_backend")
async def test_process_goal_progress_follow_up_job_marks_missing_result_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _snapshot()
    save_results = AsyncMock()
    mark_completed = AsyncMock()
    mark_failed = AsyncMock()

    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(processor, "verify_conversation_access", AsyncMock(return_value=True))
    monkeypatch.setattr(internal_wake_jobs, "save_results", save_results)
    monkeypatch.setattr(internal_wake_jobs, "mark_completed", mark_completed)
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", mark_failed)
    monkeypatch.setattr(GoalService, "get_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", AsyncMock(return_value=None))

    await processor.process_goal_progress_follow_up_job(
        tenant_id="tenant_a",
        job_id=_JOB_ID,
        goal_id=_GOAL_ID,
        goal_version=4,
        reason_key="resumed",
        user_id=_USER_ID,
    )

    mark_completed.assert_not_awaited()
    mark_failed.assert_awaited_once()
    assert save_results.await_args.args[1][0]["success"] is False


@pytest.mark.usefixtures("internal_wake_backend")
async def test_process_goal_progress_follow_up_job_rejects_revoked_editor_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _snapshot()
    save_results = AsyncMock()
    mark_failed = AsyncMock()
    run_progress = AsyncMock()

    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(processor, "verify_conversation_access", AsyncMock(return_value=False))
    monkeypatch.setattr(internal_wake_jobs, "save_results", save_results)
    monkeypatch.setattr(internal_wake_jobs, "mark_completed", AsyncMock())
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", mark_failed)
    monkeypatch.setattr(GoalService, "get_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", run_progress)

    await processor.process_goal_progress_follow_up_job(
        tenant_id="tenant_a",
        job_id=_JOB_ID,
        goal_id=_GOAL_ID,
        goal_version=4,
        reason_key="reopened",
        user_id=_USER_ID,
    )

    run_progress.assert_not_awaited()
    mark_failed.assert_awaited_once()
    assert save_results.await_args.args[1][0]["success"] is False


@pytest.mark.usefixtures("internal_wake_backend")
async def test_process_goal_progress_follow_up_job_uses_current_snapshot_after_version_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _snapshot().model_copy(update={"goal": _snapshot().goal.model_copy(update={"version": 5})})
    save_results = AsyncMock()
    mark_completed = AsyncMock()
    run_progress = AsyncMock(return_value=snapshot)

    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(processor, "verify_conversation_access", AsyncMock(return_value=True))
    monkeypatch.setattr(internal_wake_jobs, "save_results", save_results)
    monkeypatch.setattr(internal_wake_jobs, "mark_completed", mark_completed)
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", AsyncMock())
    monkeypatch.setattr(GoalService, "get_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", run_progress)

    await processor.process_goal_progress_follow_up_job(
        tenant_id="tenant_a",
        job_id=_JOB_ID,
        goal_id=_GOAL_ID,
        goal_version=4,
        reason_key="resumed",
        user_id=_USER_ID,
    )

    assert save_results.await_args.args[1][0]["result"] == {
        "status": "completed",
        "goal_id": _GOAL_ID,
        "goal_status": "in_progress",
        "enqueued_goal_version": 4,
        "completed_goal_version": 5,
    }
    mark_completed.assert_awaited_once_with(make_batch_job_ownership(_JOB_ID))
    run_progress.assert_awaited_once_with(
        snapshot,
        reason_key="resumed",
        allow_waiting_start=False,
        run_user_id=_USER_ID,
        wake_reason=None,
        wake_payload=None,
    )
