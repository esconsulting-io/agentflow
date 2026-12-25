from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from pydantic import BaseModel
import pytest

from agentflow_core import conversation_part_store
from agentflow_core.agents.goal_background_run_guard import GoalBackgroundRunInFlightError
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.batch import internal_wake_jobs
from agentflow_core.batch.job_store import RetryProcessingOutcome
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.context.tool_context import build_internal_proxy_principal, clear_context
from agentflow_core.database.connection import tenant_context
from agentflow_core.goals.models import GoalRunData, GoalSnapshot
from agentflow_core.goals.service_support import GoalContinuationRequestRecord
from agentflow_core.models.approval_models import ApprovalStatus
from agentflow_core.models.executable import Event, EventType
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.workers import agent_jobs as processor, background_execution
from tests.fixtures.batch_jobs import make_batch_job_ownership
from tests.fixtures.internal_wake_jobs import internal_wake_backend  # noqa: F401
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.asyncio]


def _goal_snapshot() -> GoalSnapshot:
    now = datetime(2026, 7, 3, 12, 0, 0)
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Book the meeting",
            status="waiting",
            version=2,
            created_at=now,
            updated_at=now,
        )
    )


def _continuation_record() -> GoalContinuationRequestRecord:
    return GoalContinuationRequestRecord(
        snapshot=_goal_snapshot(),
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        event_type="continuation_requested",
        actor_type="workflow",
        actor_id="workflow_run_1",
        continuation_status="active",
    )


def _background_run_conflict() -> GoalBackgroundRunInFlightError:
    return GoalBackgroundRunInFlightError(
        conversation_id="conv_1",
        active_run=SimpleNamespace(id="run_active", root_call_id="root_active"),
    )


async def _hold_processing_lease(**kwargs) -> None:
    await kwargs["stop_event"].wait()


def _artifact_progress_payload() -> dict[str, str]:
    return {
        "operation": "goal_progress_after_artifact_action",
        "conversation_id": "conv_1",
        "artifact_action_part_id": "ctx_action_art_1_sent",
        "model_policy_overlay": None,
        "runtime_scope_snapshot": None,
        "budget_context": tenant_budget_context("tenant_1").model_dump(mode="json", by_alias=True),
    }


@pytest.mark.usefixtures("internal_wake_backend")
async def test_artifact_follow_up_job_restores_persisted_kb_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import artifact_follow_up as follow_up

    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),)
        )
    )
    trigger = AsyncMock()
    mark_completed = AsyncMock(return_value=True)
    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(internal_wake_jobs, "mark_completed", mark_completed)
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", AsyncMock())
    monkeypatch.setattr(processor, "set_full_context", Mock())
    monkeypatch.setattr(processor, "clear_context", Mock())
    monkeypatch.setattr(follow_up, "trigger_artifact_action_follow_up", trigger)

    await processor.process_artifact_goal_follow_up_job(
        "job_artifact_1",
        request_payload={
            "operation": "artifact_action_follow_up",
            "conversation_id": "conv_1",
            "artifact_id": "artifact-1",
            "artifact_type": "choice_card",
            "label": "Choice",
            "action_name": "selected",
            "event_id": "event-1",
            "artifact_action_part_id": "ctx_action_artifact-1_selected_event-1",
            "summary": {"choice": "A"},
            "seed_part_id": "seed-1",
            "knowledge_base_scope": projection.to_payload(),
            "model_policy_overlay": None,
            "runtime_scope_snapshot": None,
            "budget_context": tenant_budget_context("tenant_1").model_dump(mode="json", by_alias=True),
        },
        tenant_id="tenant_1",
        user_id=canonical_test_user_id("auth0|user_1"),
    )

    assert trigger.await_args.kwargs["knowledge_base_scope"] == projection
    mark_completed.assert_awaited_once_with(make_batch_job_ownership("job_artifact_1"))


@pytest.mark.usefixtures("internal_wake_backend")
async def test_artifact_progress_job_restores_persisted_kb_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import artifact_follow_up as follow_up

    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),)
        )
    )
    trigger = AsyncMock()
    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(internal_wake_jobs, "mark_completed", AsyncMock(return_value=True))
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", AsyncMock())
    monkeypatch.setattr(processor, "set_full_context", Mock())
    monkeypatch.setattr(processor, "clear_context", Mock())
    monkeypatch.setattr(follow_up, "trigger_goal_progress_after_artifact_action", trigger)

    await processor.process_artifact_goal_follow_up_job(
        "job_artifact_1",
        request_payload={
            **_artifact_progress_payload(),
            "knowledge_base_scope": projection.to_payload(),
            "model_policy_overlay": None,
        },
        tenant_id="tenant_1",
        user_id=canonical_test_user_id("auth0|user_1"),
    )

    assert trigger.await_args.kwargs["knowledge_base_scope"] == projection


@pytest.mark.usefixtures("internal_wake_backend")
async def test_goal_continuation_job_requeues_when_conversation_run_is_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import goal_continuation_runner
    from agentflow_core.goal_runs.goal_service import GoalService

    defer_error = _background_run_conflict()
    retry_processing_job = AsyncMock(return_value=True)
    save_results = AsyncMock()
    mark_failed = AsyncMock()
    mark_completed = AsyncMock()

    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(internal_wake_jobs, "defer_processing_job", retry_processing_job)
    monkeypatch.setattr(internal_wake_jobs, "save_results", save_results)
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", mark_failed)
    monkeypatch.setattr(internal_wake_jobs, "mark_completed", mark_completed)
    monkeypatch.setattr(GoalService, "get_continuation_request_record", AsyncMock(return_value=_continuation_record()))
    monkeypatch.setattr(goal_continuation_runner, "run_goal_wake_follow_up", AsyncMock(side_effect=defer_error))

    await processor.process_goal_continuation_follow_up_job(
        tenant_id="tenant_a",
        job_id="job_1",
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        user_id=canonical_test_user_id("auth0|user_1"),
    )

    retry_processing_job.assert_awaited_once()
    save_results.assert_not_awaited()
    mark_failed.assert_not_awaited()
    mark_completed.assert_not_awaited()


@pytest.mark.usefixtures("internal_wake_backend")
async def test_goal_continuation_job_stops_when_retry_claim_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import goal_continuation_runner
    from agentflow_core.goal_runs.goal_service import GoalService

    record_checkpoint = AsyncMock()
    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(
        internal_wake_jobs,
        "defer_processing_job",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(internal_wake_jobs, "save_results", AsyncMock())
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", AsyncMock())
    monkeypatch.setattr(GoalService, "get_continuation_request_record", AsyncMock(return_value=_continuation_record()))
    monkeypatch.setattr(GoalService, "record_checkpoint", record_checkpoint)
    monkeypatch.setattr(
        goal_continuation_runner,
        "run_goal_wake_follow_up",
        AsyncMock(side_effect=_background_run_conflict()),
    )

    await processor.process_goal_continuation_follow_up_job(
        tenant_id="tenant_a",
        job_id="job_1",
        continuation_id="gcont_1",
        idempotency_key="reply_1",
        user_id=canonical_test_user_id("auth0|user_1"),
    )

    internal_wake_jobs.defer_processing_job.assert_awaited_once()
    record_checkpoint.assert_not_awaited()
    internal_wake_jobs.save_results.assert_not_awaited()
    internal_wake_jobs.mark_failed.assert_not_awaited()


@pytest.mark.usefixtures("internal_wake_backend")
async def test_goal_start_job_requeues_background_run_conflict_without_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import goal_start_follow_up
    from agentflow_core.goal_runs.goal_service import GoalService

    conflict = _background_run_conflict()
    retry = AsyncMock(return_value=True)
    busy_failure = AsyncMock()

    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(internal_wake_jobs, "defer_processing_job", retry)
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", AsyncMock())
    monkeypatch.setattr(internal_wake_jobs, "save_results", AsyncMock())
    monkeypatch.setattr(GoalService, "get_goal", AsyncMock(return_value=_goal_snapshot()))
    monkeypatch.setattr(goal_start_follow_up, "run_goal_start_follow_up", AsyncMock(side_effect=conflict))
    monkeypatch.setattr(goal_start_follow_up, "record_goal_start_busy_failure", busy_failure)

    await processor.process_goal_start_follow_up_job(
        tenant_id="tenant_a",
        job_id="job_start_1",
        goal_id="goal_1",
        conversation_run_id="run_1",
        root_call_id="root_1",
        user_id=canonical_test_user_id("auth0|user_1"),
    )

    retry.assert_awaited_once_with(
        make_batch_job_ownership("job_start_1"),
        str(conflict),
        delay_seconds=30,
    )
    busy_failure.assert_not_awaited()
    internal_wake_jobs.mark_failed.assert_not_awaited()
    internal_wake_jobs.save_results.assert_not_awaited()


@pytest.mark.usefixtures("internal_wake_backend")
async def test_goal_progress_job_requeues_background_run_conflict_without_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import goal_progress_follow_up
    from agentflow_core.goal_runs.goal_service import GoalService

    conflict = _background_run_conflict()
    retry = AsyncMock(return_value=True)
    busy_failure = AsyncMock()

    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(internal_wake_jobs, "defer_processing_job", retry)
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", AsyncMock())
    monkeypatch.setattr(internal_wake_jobs, "save_results", AsyncMock())
    monkeypatch.setattr(processor, "verify_conversation_access", AsyncMock(return_value=True))
    monkeypatch.setattr(GoalService, "get_goal", AsyncMock(return_value=_goal_snapshot()))
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", AsyncMock(side_effect=conflict))
    monkeypatch.setattr(goal_progress_follow_up, "record_goal_progress_busy_failure", busy_failure)

    await processor.process_goal_progress_follow_up_job(
        tenant_id="tenant_a",
        job_id="job_progress_1",
        goal_id="goal_1",
        goal_version=2,
        reason_key="resume",
        user_id=canonical_test_user_id("auth0|user_1"),
    )

    retry.assert_awaited_once_with(
        make_batch_job_ownership("job_progress_1"),
        str(conflict),
        delay_seconds=30,
    )
    busy_failure.assert_not_awaited()
    internal_wake_jobs.mark_failed.assert_not_awaited()
    internal_wake_jobs.save_results.assert_not_awaited()


async def test_due_system_recheck_enters_the_goal_wake_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import goal_wake
    from agentflow_core.goals.wake_types import WakeReason

    wake = AsyncMock()
    mark_completed = AsyncMock()
    monkeypatch.setattr(processor, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(processor, "save_results", AsyncMock())
    monkeypatch.setattr(processor, "mark_completed", mark_completed)
    monkeypatch.setattr(goal_wake, "wake_goal", wake)

    payload = {"purpose": "System re-check", "root_call_id": "root_1"}
    await processor.process_goal_timer_job(
        job_id="goal_timer_1",
        goal_id="goal_1",
        continuation_id="gcont_system_1",
        branch_id="system_recheck",
        wake_reason="system_recheck",
        wake_payload=payload,
    )

    wake.assert_awaited_once_with(
        "goal_1",
        reason=WakeReason.SYSTEM_RECHECK,
        payload=payload,
        continuation_id="gcont_system_1",
        branch_id=None,
    )
    mark_completed.assert_awaited_once_with(make_batch_job_ownership("goal_timer_1"))


async def test_system_recheck_job_requeues_a_transient_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import goal_wake
    from agentflow_core.config import settings as config_settings

    monkeypatch.setattr(config_settings.settings, "GOAL_BACKGROUND_JOB_MAX_ATTEMPTS", 7)
    retry = AsyncMock(return_value=RetryProcessingOutcome.REQUEUED)
    monkeypatch.setattr(processor, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(processor, "retry_processing_job", retry)
    monkeypatch.setattr(processor, "save_results", AsyncMock())
    monkeypatch.setattr(processor, "mark_failed", AsyncMock())
    monkeypatch.setattr(goal_wake, "wake_goal", AsyncMock(side_effect=RuntimeError("database unavailable")))

    await processor.process_goal_timer_job(
        job_id="goal_timer_1",
        goal_id="goal_1",
        continuation_id="gcont_system_1",
        branch_id="system_recheck",
        wake_reason="system_recheck",
        wake_payload={"purpose": "System re-check", "root_call_id": "root_1"},
    )

    retry.assert_awaited_once_with(
        make_batch_job_ownership("goal_timer_1"),
        "database unavailable",
        max_attempts=7,
        retry_backoff_seconds=30,
    )
    processor.save_results.assert_not_awaited()
    processor.mark_failed.assert_not_awaited()


@pytest.mark.usefixtures("internal_wake_backend")
async def test_artifact_progress_job_requeues_background_run_conflict_without_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import artifact_follow_up as follow_up

    conflict = _background_run_conflict()
    busy_failure = AsyncMock()
    retry = AsyncMock(return_value=True)

    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(internal_wake_jobs, "defer_processing_job", retry)
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", AsyncMock())
    monkeypatch.setattr(processor, "set_full_context", Mock())
    monkeypatch.setattr(processor, "clear_context", Mock())
    monkeypatch.setattr(follow_up, "trigger_goal_progress_after_artifact_action", AsyncMock(side_effect=conflict))
    monkeypatch.setattr(follow_up, "record_artifact_goal_progress_busy_failure", busy_failure)

    await processor.process_artifact_goal_follow_up_job(
        "job_artifact_1",
        request_payload=_artifact_progress_payload(),
        tenant_id="tenant_1",
        user_id=canonical_test_user_id("auth0|user_1"),
    )

    retry.assert_awaited_once_with(
        make_batch_job_ownership("job_artifact_1"),
        str(conflict),
        delay_seconds=30,
    )
    busy_failure.assert_not_awaited()
    internal_wake_jobs.mark_failed.assert_not_awaited()


@pytest.mark.usefixtures("internal_wake_backend")
async def test_goal_check_now_job_runs_waiting_reassessment(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentflow_core.agents import goal_background_run_guard, goal_progress_follow_up
    from agentflow_core.agents.goal_check_now_jobs import USER_CHECK_NOW_SEED_NOTE
    from agentflow_core.goal_runs.goal_service import GoalService

    snapshot = _goal_snapshot()
    updated = snapshot.model_copy(
        update={"goal": snapshot.goal.model_copy(update={"status": "in_progress", "version": 3})}
    )
    run_follow_up = AsyncMock(return_value=updated)

    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(internal_wake_jobs, "mark_completed", AsyncMock())
    monkeypatch.setattr(GoalService, "get_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(goal_background_run_guard, "ensure_goal_background_run_slot", AsyncMock())
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", run_follow_up)

    await processor.process_goal_check_now_job(
        tenant_id="tenant_a",
        user_id=canonical_test_user_id("auth0|user_1"),
        job_id="goal_check_now_goal_1_2",
        goal_id="goal_1",
        expected_goal_version=2,
    )

    run_follow_up.assert_awaited_once_with(
        snapshot,
        reason_key="user_check_now",
        seed_note=USER_CHECK_NOW_SEED_NOTE,
        allow_waiting_start=True,
        expected_start_version=2,
    )
    internal_wake_jobs.mark_completed.assert_awaited_once_with(make_batch_job_ownership("goal_check_now_goal_1_2"))


@pytest.mark.usefixtures("internal_wake_backend")
async def test_goal_check_now_job_skips_stale_version(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentflow_core.agents import goal_progress_follow_up
    from agentflow_core.goal_runs.goal_service import GoalService

    snapshot = _goal_snapshot()

    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(internal_wake_jobs, "mark_completed", AsyncMock())
    monkeypatch.setattr(GoalService, "get_goal", AsyncMock(return_value=snapshot))
    run_follow_up = AsyncMock()
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", run_follow_up)

    await processor.process_goal_check_now_job(
        tenant_id="tenant_a",
        user_id=canonical_test_user_id("auth0|user_1"),
        job_id="goal_check_now_goal_1_1",
        goal_id="goal_1",
        expected_goal_version=1,
    )

    run_follow_up.assert_not_awaited()
    internal_wake_jobs.mark_completed.assert_awaited_once_with(make_batch_job_ownership("goal_check_now_goal_1_1"))


@pytest.mark.usefixtures("internal_wake_backend")
async def test_goal_check_now_job_defers_when_conversation_run_starts_after_enqueue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import goal_background_run_guard, goal_progress_follow_up
    from agentflow_core.goal_runs.goal_service import GoalService

    active_run = SimpleNamespace(id="run_active", root_call_id="root_active")
    defer_error = GoalBackgroundRunInFlightError(conversation_id="conv_1", active_run=active_run)

    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(internal_wake_jobs, "defer_processing_job", AsyncMock(return_value=True))
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", AsyncMock())
    monkeypatch.setattr(internal_wake_jobs, "mark_completed", AsyncMock())
    monkeypatch.setattr(GoalService, "get_goal", AsyncMock(return_value=_goal_snapshot()))
    monkeypatch.setattr(
        goal_background_run_guard,
        "ensure_goal_background_run_slot",
        AsyncMock(side_effect=defer_error),
    )
    run_follow_up = AsyncMock()
    monkeypatch.setattr(goal_progress_follow_up, "run_goal_progress_follow_up", run_follow_up)

    await processor.process_goal_check_now_job(
        tenant_id="tenant_a",
        user_id=canonical_test_user_id("auth0|user_1"),
        job_id="goal_check_now_goal_1_2",
        goal_id="goal_1",
        expected_goal_version=2,
    )

    internal_wake_jobs.defer_processing_job.assert_awaited_once_with(
        make_batch_job_ownership("goal_check_now_goal_1_2"),
        str(defer_error),
        delay_seconds=10.0,
    )
    run_follow_up.assert_not_awaited()
    internal_wake_jobs.mark_failed.assert_not_awaited()
    internal_wake_jobs.mark_completed.assert_not_awaited()


@pytest.fixture
def interaction_store(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Fake the conversation and execution stores that background interaction projection writes to."""
    store = SimpleNamespace(
        reserve_seq=AsyncMock(return_value=7),
        record_interaction_event=AsyncMock(),
        get_marker=AsyncMock(return_value=None),
        create_marker=AsyncMock(),
        update_marker=AsyncMock(),
        resolve_marker=AsyncMock(),
    )
    monkeypatch.setattr(conversation_part_store, "reserve_conversation_part_seq_block", store.reserve_seq)
    monkeypatch.setattr(
        background_execution.ExecutionService, "record_interaction_event", store.record_interaction_event
    )
    for name in ("get_marker", "create_marker", "update_marker", "resolve_marker"):
        monkeypatch.setattr(background_execution.ConversationService, name, getattr(store, name))
    return store


async def test_background_sub_agent_interaction_projects_marker_without_duplicate_part(
    interaction_store: SimpleNamespace,
):
    async def _runner():
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id="nested-tool-call",
            content={"id": "approval-1", "tool_name": "send_email"},
        )

    await background_execution._consume_background_runner_events(
        runner=_runner(),
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="sub-agent",
        tool_call_id="sub-agent-call",
    )

    # A nested call's interaction is already a part of the child's own trace: only the marker is projected.
    interaction_store.record_interaction_event.assert_not_awaited()
    interaction_store.create_marker.assert_awaited_once()
    assert interaction_store.create_marker.await_args.kwargs["value"]["role"] == "sub-agent"


async def test_background_sub_agent_boundary_interaction_persists_part(interaction_store: SimpleNamespace):
    async def _runner():
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id="sub-agent-call",
            content={"id": "approval-1", "tool_name": "ResearchAgent"},
        )

    await background_execution._consume_background_runner_events(
        runner=_runner(),
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="sub-agent",
        tool_call_id="sub-agent-call",
    )

    interaction_store.record_interaction_event.assert_awaited_once()
    assert interaction_store.record_interaction_event.await_args.kwargs["call_id"] == "sub-agent-call"
    interaction_store.create_marker.assert_awaited_once()
    assert interaction_store.create_marker.await_args.kwargs["value"]["role"] == "sub-agent"


async def test_background_tool_interaction_still_persists_event_and_marker(interaction_store: SimpleNamespace):
    async def _runner():
        yield Event(
            type=EventType.QUESTION_REQUIRED,
            call_id="call-1",
            content={"id": "question-1", "question": "Need input?"},
        )

    await background_execution._consume_background_runner_events(
        runner=_runner(),
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="tool",
        tool_call_id="call-1",
    )

    interaction_store.record_interaction_event.assert_awaited_once()
    interaction_store.create_marker.assert_awaited_once()
    marker = interaction_store.create_marker.await_args.kwargs
    assert marker["kind"] == "needs_reply"
    assert marker["value"]["role"] == "tool"


async def test_approved_sub_agent_runner_gates_child_until_approved() -> None:
    class HandoffInput(BaseModel):
        message: str
        blocking: bool = True

    class FakeSubAgent:
        id = "sub-agent-id"
        args_schema = HandoffInput
        description = "Needs approval"
        control_field_names = frozenset({"blocking"})

        def __init__(self) -> None:
            self.ran = False

        def get_display_metadata(self):
            return {"display_name": "Approval Sub"}

        async def execute_as_tool(self, message: str, **kwargs):
            self.ran = True
            yield Event.end(
                call_id=kwargs["call_id"],
                parent_call_id=kwargs["parent_call_id"],
                root_call_id=kwargs["root_call_id"],
                result={"message": message},
            )

    get_approval_manager.cache_clear()
    user_id = canonical_test_user_id("auth0|approval-user")
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=user_id,
        agent_id="agent-parent",
        auth_principal=build_internal_proxy_principal(tenant_id="tenant-a", user_id=user_id),
    )
    async with tenant_context("tenant-a"):
        try:
            sub_agent = FakeSubAgent()
            runner = background_execution._approved_sub_agent_runner(
                sub_agent=sub_agent,
                approval_config=ApprovalConfig(timeout_seconds=30),
                tool_args={"message": "go"},
                tool_call_id="call-child",
                tool_name="FakeSubAgent",
                conversation_id=None,
                message_id=None,
                parent_call_id="call-parent",
                root_call_id="call-root",
                cancellation_token=asyncio.Event(),
                runner_kwargs={
                    "call_id": "call-child",
                    "parent_call_id": "call-parent",
                    "root_call_id": "call-root",
                },
                unattended=False,
            )
            iterator = runner.__aiter__()
            required = await iterator.__anext__()

            assert required.type == EventType.APPROVAL_REQUIRED
            assert required.call_id == "call-child"
            assert required.parent_call_id == "call-parent"
            assert sub_agent.ran is False

            await get_approval_manager().respond_to_approval(
                required.content["id"],
                ApprovalStatus.APPROVED,
                canonical_test_user_id("auth0|approval-user"),
                modified_arguments={"message": "approved"},
            )

            approved = await iterator.__anext__()
            assert approved.type == EventType.APPROVAL_APPROVED
            terminal = await iterator.__anext__()
            assert terminal.type == EventType.END
            assert terminal.content["result"]["message"] == '{"message": "approved", "blocking": false}'
            assert sub_agent.ran is True
        finally:
            clear_context()
            get_approval_manager.cache_clear()


async def test_background_sub_agent_job_uses_saved_controls_without_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    class HandoffInput(BaseModel):
        message: str
        blocking: bool = True
        temperature: float
        voice: str

    class FakeSubAgent:
        args_schema = HandoffInput
        control_field_names = frozenset({"blocking", "temperature", "voice"})

        def __init__(self) -> None:
            self.controls = {}

        def execute_as_tool(self, message: str, **kwargs):
            # The controls are bound when the runner is built, before the job is claimed.
            self.controls = {key: kwargs[key] for key in self.control_field_names}

            async def _runner():
                yield Event.end(
                    call_id=kwargs["call_id"],
                    parent_call_id=kwargs["parent_call_id"],
                    root_call_id=kwargs["root_call_id"],
                    result={"message": message},
                )

            return _runner()

    sub_agent = FakeSubAgent()
    # The job is no longer queued, so the claimed lifecycle is skipped once the runner is built.
    monkeypatch.setattr(background_execution, "mark_processing", AsyncMock(return_value=None))

    await background_execution.process_sub_agent_job(
        job_id="job-bg",
        sub_agent=sub_agent,
        raw_args='{"message":"go","blocking":false,"temperature":0.2,"voice":"friendly"}',
        tool_call_id="call-bg",
        tool_name="FakeSubAgent",
        conversation_id=None,
        message_id=None,
        parent_call_id="parent-bg",
        root_call_id="root-bg",
        scoped_history=[],
        depth=1,
        temperature=0.9,
        voice="candid",
    )

    # ``temperature`` is no longer a tool-call argument: a job stored with one runs with its saved temperature.
    assert sub_agent.controls == {"blocking": False, "temperature": 0.9, "voice": "friendly"}


async def test_background_execution_timeout_pauses_while_waiting_for_user() -> None:
    assert background_execution._remaining_execution_timeout(10, elapsed=1200, waiting_for_user=True) == 10
    assert background_execution._remaining_execution_timeout(10, elapsed=3, waiting_for_user=False) == 7


async def test_background_runner_excludes_approval_wait_from_execution_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_decision = asyncio.Event()
    execution_finished = asyncio.Event()
    approval_wait_started = asyncio.Event()
    approval_wait_finished = asyncio.Event()
    clock_values = iter((0.0, 0.0, 1200.0, 1201.0))
    clock_calls = 0

    def _monotonic() -> float:
        nonlocal clock_calls
        clock_calls += 1
        if clock_calls == 2:
            approval_wait_started.set()
        elif clock_calls == 3:
            approval_wait_finished.set()
        return next(clock_values)

    async def _runner():
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id="call-1",
            content={"id": "approval-1"},
        )
        await approval_decision.wait()
        yield Event(
            type=EventType.APPROVAL_APPROVED,
            call_id="call-1",
            content={"id": "approval-1"},
        )
        await execution_finished.wait()
        yield Event.end(call_id="call-1", result={"success": True})

    monkeypatch.setattr(background_execution, "monotonic", _monotonic)
    result_task = asyncio.create_task(
        background_execution.await_background_runner_result(
            runner=_runner(),
            conversation_id=None,
            root_call_id=None,
            job_id="job-1",
            role="tool",
            tool_call_id="call-1",
            cancellation_token=asyncio.Event(),
            timeout_seconds=2,
        )
    )
    await approval_wait_started.wait()
    approval_decision.set()
    await approval_wait_finished.wait()
    execution_finished.set()
    result, status, _run_metadata = await result_task

    assert result == {"success": True}
    assert status == "completed"


async def test_background_runner_times_out_when_execution_budget_is_exhausted() -> None:
    async def _runner():
        await asyncio.Event().wait()
        yield Event.end(call_id="call-1", result={"success": True})

    with pytest.raises(asyncio.TimeoutError):
        await background_execution.await_background_runner_result(
            runner=_runner(),
            conversation_id=None,
            root_call_id=None,
            job_id="job-1",
            role="tool",
            tool_call_id="call-1",
            cancellation_token=asyncio.Event(),
            timeout_seconds=0,
        )


async def test_background_runner_reports_approval_wait_state_changes() -> None:
    interaction_state_changes: asyncio.Queue[tuple[str, bool]] = asyncio.Queue()

    async def _runner():
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id="call-1",
            content={"id": "approval-1"},
        )
        yield Event(
            type=EventType.APPROVAL_PENDING,
            call_id="call-1",
            content={"id": "approval-1"},
        )
        yield Event(
            type=EventType.APPROVAL_APPROVED,
            call_id="call-1",
            content={"id": "approval-1"},
        )
        yield Event.end(call_id="call-1", result={"success": True})

    result, status, _run_metadata = await background_execution._consume_background_runner_events(
        runner=_runner(),
        conversation_id=None,
        root_call_id=None,
        job_id="job-1",
        role="tool",
        tool_call_id="call-1",
        interaction_state_changes=interaction_state_changes,
    )

    assert result == {"success": True}
    assert status == "completed"
    assert interaction_state_changes.get_nowait() == ("approval-1", True)
    assert interaction_state_changes.get_nowait() == ("approval-1", False)
    assert interaction_state_changes.empty()


async def test_background_approval_pending_heartbeat_is_transport_only(interaction_store: SimpleNamespace) -> None:

    await background_execution._persist_background_interaction_event(
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="tool",
        event=Event(
            type=EventType.APPROVAL_PENDING,
            call_id="call-1",
            content={"id": "approval-1"},
        ),
    )

    interaction_store.record_interaction_event.assert_not_awaited()
    for marker_write in ("get_marker", "create_marker", "update_marker", "resolve_marker"):
        getattr(interaction_store, marker_write).assert_not_awaited()


async def test_nested_approval_pending_heartbeat_keeps_marker_active(monkeypatch: pytest.MonkeyPatch) -> None:
    approval_marker_id = background_execution._background_interaction_marker_id(
        "conv-1", "needs_approval", "approval-1"
    )
    reply_marker_id = background_execution._background_interaction_marker_id("conv-1", "needs_reply", "approval-1")
    get_marker = AsyncMock(
        return_value=SimpleNamespace(
            state="active",
            value={},
            resolved_at=None,
        )
    )
    create_marker = AsyncMock()
    update_marker = AsyncMock()
    resolve_marker = AsyncMock()
    monkeypatch.setattr(background_execution.ConversationService, "get_marker", get_marker)
    monkeypatch.setattr(background_execution.ConversationService, "create_marker", create_marker)
    monkeypatch.setattr(background_execution.ConversationService, "update_marker", update_marker)
    monkeypatch.setattr(background_execution.ConversationService, "resolve_marker", resolve_marker)

    await background_execution._sync_background_interaction_marker(
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="sub-agent",
        event=Event(
            type=EventType.APPROVAL_PENDING,
            call_id="nested-call",
            content={"id": "approval-1", "escalated": True},
        ),
    )

    get_marker.assert_awaited_once_with(approval_marker_id)
    update_marker.assert_awaited_once_with(
        approval_marker_id,
        state="active",
        value={
            "request_id": "approval-1",
            "call_id": "nested-call",
            "parent_call_id": None,
            "root_call_id": "root-1",
            "background": True,
            "job_id": "job-1",
            "role": "sub-agent",
            "escalated": True,
        },
    )
    assert update_marker.await_args.args[0] != reply_marker_id
    assert update_marker.await_args.kwargs["state"] == "active"
    assert update_marker.await_args.kwargs["value"]["escalated"] is True
    create_marker.assert_not_awaited()
    resolve_marker.assert_not_awaited()


async def test_repeated_approval_pending_heartbeat_does_not_rewrite_unchanged_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker_value = {
        "request_id": "approval-1",
        "call_id": "nested-call",
        "parent_call_id": None,
        "root_call_id": "root-1",
        "background": True,
        "job_id": "job-1",
        "role": "sub-agent",
        "escalated": True,
    }
    get_marker = AsyncMock(
        return_value=SimpleNamespace(
            state="active",
            value=marker_value,
            resolved_at=None,
        )
    )
    update_marker = AsyncMock()
    monkeypatch.setattr(background_execution.ConversationService, "get_marker", get_marker)
    monkeypatch.setattr(background_execution.ConversationService, "update_marker", update_marker)

    await background_execution._sync_background_interaction_marker(
        conversation_id="conv-1",
        root_call_id="root-1",
        job_id="job-1",
        role="sub-agent",
        event=Event(
            type=EventType.APPROVAL_PENDING,
            call_id="nested-call",
            content={"id": "approval-1", "escalated": True},
        ),
    )

    update_marker.assert_not_awaited()
