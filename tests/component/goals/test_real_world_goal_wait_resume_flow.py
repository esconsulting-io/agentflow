from __future__ import annotations

from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.agents.goal_continuation_runner import goal_wake_follow_up_part_id
from agentflow_core.agents.goal_follow_up_context import GoalFollowUpContext
from agentflow_core.agents.goal_wake import WakeResult
from agentflow_core.agents.root_agent_follow_up_service import AgentFollowUpResult
from agentflow_core.app.endpoints import goal_continuations
from agentflow_core.app.endpoints.principal_guards import MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE
from agentflow_core.app.schemas.goals import GoalContinuationCallbackRequest
from agentflow_core.batch import internal_wake_jobs
import agentflow_core.batch.goal_continuation_jobs as continuation_jobs
from agentflow_core.batch.goal_continuation_jobs import (
    GOAL_CONTINUATION_FOLLOW_UP_OPERATION,
    goal_continuation_follow_up_job_id,
)
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.models import GoalEventData, GoalRunData, GoalSnapshot
from agentflow_core.goals.service_support import GoalContinuationRequestRecord
from agentflow_core.goals.turn_context import add_goal_prompt_blocks
from agentflow_core.identity.principal import AuthenticatedPrincipal
import agentflow_core.workers.agent_jobs as processor_module
from tests.fixtures.batch_jobs import make_batch_job_ownership
from tests.fixtures.internal_wake_jobs import internal_wake_backend  # noqa: F401
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture


def _now() -> datetime:
    return datetime(2026, 6, 18, 12, 0, 0)


def _machine(scopes: list[str]) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("svc|workflow"),
        tenant_name="tenant_a",
        principal_type="machine",
        token_scopes=scopes,
    )


def _snapshot(*, status: str = "waiting", version: int = 2) -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Get Alex to accept the Contoso meeting",
            status=status,
            version=version,
            created_by_user_id="user_goal_owner",
            created_at=_now(),
            updated_at=_now(),
        )
    )


def _world_wake_record() -> GoalContinuationRequestRecord:
    return GoalContinuationRequestRecord(
        snapshot=_snapshot(),
        continuation_id="gcont_calendar_acceptance",
        idempotency_key="calendar_event_accepted_1",
        event_type="continuation_requested",
        actor_type="workflow",
        summary="Alex accepted the calendar invitation.",
        source_event_id="calendar_event_accepted_1",
        actor_id="workflow_run_calendar_acceptance",
        metadata={
            "wakeResult": {
                "branchKey": "calendar_acceptance",
                "terminalState": "accepted",
                "label": "Calendar acceptance received",
            },
            "event": {
                "provider": "google_calendar",
                "eventId": "evt_123",
                "attendee": "alex@example.com",
                "responseStatus": "accepted",
            },
            "wake": {
                "reason": "event_fired",
                "payload": {
                    "actor_id": "workflow_run_calendar_acceptance",
                    "summary": "Alex accepted the calendar invitation.",
                    "source_event_id": "calendar_event_accepted_1",
                    "idempotency_key": "calendar_event_accepted_1",
                },
            },
        },
        continuation_status="active",
    )


def _follow_up_context(snapshot: GoalSnapshot) -> GoalFollowUpContext:
    request_context = RuntimeContext(memory_enabled=True)
    add_goal_prompt_blocks(request_context, snapshot=snapshot)
    return GoalFollowUpContext(snapshot=snapshot, request_context=request_context)


@pytest.mark.usefixtures("internal_wake_backend")
async def test_external_world_event_returns_waiting_ack_then_worker_completes_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.agents import goal_continuation_runner

    record = _world_wake_record()
    captured_job: dict[str, object] = {}

    async def fake_create_job(**kwargs):
        captured_job.update(kwargs)
        return None

    monkeypatch.setattr(
        goal_continuations.GoalService,
        "list_recent_events",
        AsyncMock(
            return_value=[
                GoalEventData(
                    id="gevt_2",
                    goal_id="goal_1",
                    conversation_id="conv_1",
                    sequence=2,
                    event_type="continuation_requested",
                    actor_type="workflow",
                    actor_id="workflow_run_calendar_acceptance",
                    created_at=_now(),
                )
            ]
        ),
    )
    monkeypatch.setattr(goal_continuations.GoalService, "list_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(goal_continuations.ConversationService, "get_marker", AsyncMock(return_value=None))
    monkeypatch.setattr(continuation_jobs, "create_job", fake_create_job)
    monkeypatch.setattr(continuation_jobs, "get_current_tenant", lambda: "tenant_a")
    principal = _machine([MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE])
    set_full_context_fixture(None, "tenant_a", principal.user_id, auth_principal=principal)

    async def fake_wake(*_args, **_kwargs):
        await continuation_jobs.enqueue_goal_continuation_follow_up(
            record,
            user_id=record.snapshot.goal.created_by_user_id,
        )
        return WakeResult(snapshot=record.snapshot, record=record)

    monkeypatch.setattr(
        goal_continuations.GoalService,
        "get_continuation",
        AsyncMock(return_value=SimpleNamespace(goal_id="goal_1")),
    )
    monkeypatch.setattr(goal_continuations, "wake_goal", AsyncMock(side_effect=fake_wake))

    monkeypatch.setattr("agentflow_core.database.clock.now_naive", AsyncMock(return_value=_now()))
    monkeypatch.setattr(
        "agentflow_core.database.clock.utc_now", AsyncMock(return_value=_now().replace(tzinfo=timezone.utc))
    )
    response = await goal_continuations.request_goal_continuation(
        GoalContinuationCallbackRequest(
            actor_id="workflow_run_calendar_acceptance",
            summary="Alex accepted the calendar invitation.",
            source_event_id="calendar_event_accepted_1",
            idempotency_key="calendar_event_accepted_1",
            metadata={key: value for key, value in (record.metadata or {}).items() if key != "wake"},
        ),
        continuation_id=record.continuation_id,
        current_principal=principal,
    )

    expected_job_id = goal_continuation_follow_up_job_id(
        continuation_id=record.continuation_id,
        idempotency_key=record.idempotency_key,
    )
    assert response.goal is not None
    assert response.goal.status == "waiting"
    assert captured_job["job_id"] == expected_job_id
    assert captured_job["user_id"] == "user_goal_owner"
    assert captured_job["items"] == [
        {
            "continuation_id": record.continuation_id,
            "idempotency_key": record.idempotency_key,
        }
    ]

    metadata = json.loads(captured_job["metadata"].to_json())
    assert metadata["operation"] == GOAL_CONTINUATION_FOLLOW_UP_OPERATION
    assert "tenant_id" not in metadata
    assert metadata["config"] == {
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "continuation_id": record.continuation_id,
        "goal_id": "goal_1",
        "idempotency_key": record.idempotency_key,
    }

    completed_snapshot = _snapshot(status="completed", version=3)
    trigger_follow_up = AsyncMock(
        return_value=AgentFollowUpResult(
            seed_part_id=goal_wake_follow_up_part_id(record),
            skipped=False,
            root_call_id="root_after_calendar_acceptance",
        )
    )
    enforce_contract = AsyncMock(return_value=completed_snapshot)
    complete_continuation = AsyncMock()
    get_record = AsyncMock(return_value=record)
    mark_processing = AsyncMock(side_effect=make_batch_job_ownership)
    save_results = AsyncMock()
    mark_completed = AsyncMock(return_value=True)
    mark_failed = AsyncMock(return_value=True)
    create_run = AsyncMock(return_value="run_1")

    monkeypatch.setattr(internal_wake_jobs, "mark_processing", mark_processing)
    monkeypatch.setattr(internal_wake_jobs, "save_results", save_results)
    monkeypatch.setattr(internal_wake_jobs, "mark_completed", mark_completed)
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", mark_failed)
    monkeypatch.setattr(GoalService, "get_continuation_request_record", get_record)
    monkeypatch.setattr(goal_continuation_runner, "ensure_goal_background_run_slot", AsyncMock(return_value=None))
    monkeypatch.setattr(
        goal_continuation_runner,
        "enforce_goal_background_turn_budget",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        goal_continuation_runner,
        "load_goal_follow_up_context",
        AsyncMock(return_value=_follow_up_context(record.snapshot)),
    )
    monkeypatch.setattr(
        goal_continuation_runner.ConversationService, "get_run_by_root_call_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        goal_continuation_runner.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(agent_id="agent_1")),
    )
    monkeypatch.setattr(goal_continuation_runner, "start_conversation_run", create_run)
    monkeypatch.setattr(goal_continuation_runner, "trigger_agent_follow_up", trigger_follow_up)
    monkeypatch.setattr(goal_continuation_runner, "enforce_goal_turn_contract", enforce_contract)
    monkeypatch.setattr(goal_continuation_runner.GoalService, "complete_continuation", complete_continuation)

    await processor_module.process_goal_continuation_follow_up_job(
        tenant_id="tenant_a",
        job_id=expected_job_id,
        continuation_id=record.continuation_id,
        idempotency_key=record.idempotency_key,
        user_id="user_goal_owner",
    )

    get_record.assert_awaited_once_with(
        record.continuation_id,
        idempotency_key=record.idempotency_key,
    )
    create_run.assert_awaited_once()
    assert create_run.await_args.kwargs["message_id"] == goal_wake_follow_up_part_id(record)
    assert create_run.await_args.kwargs["user_id"] == "user_goal_owner"
    trigger_follow_up.assert_awaited_once()
    follow_up_kwargs = trigger_follow_up.await_args.kwargs
    assert follow_up_kwargs["conversation_id"] == "conv_1"
    assert follow_up_kwargs["seed_part_id"] == goal_wake_follow_up_part_id(record)
    assert follow_up_kwargs["run_kwargs"]["request_context"].goal_mode_active is True
    assert "Alex accepted the calendar invitation." in follow_up_kwargs["prompt"]
    assert "google_calendar" in follow_up_kwargs["prompt"]
    assert "accepted" in follow_up_kwargs["prompt"]
    enforce_contract.assert_awaited_once_with("goal_1", "root_after_calendar_acceptance")
    complete_continuation.assert_awaited_once()
    save_results.assert_awaited_once()
    saved_result = save_results.await_args.args[1][0]["result"]
    assert saved_result == {
        "status": "completed",
        "continuation_id": record.continuation_id,
        "goal_id": "goal_1",
        "goal_status": "completed",
    }
    mark_completed.assert_awaited_once_with(make_batch_job_ownership(expected_job_id))
    mark_failed.assert_not_awaited()


@pytest.mark.usefixtures("internal_wake_backend")
async def test_external_world_follow_up_rejects_job_user_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    record = _world_wake_record()
    job_id = goal_continuation_follow_up_job_id(
        continuation_id=record.continuation_id,
        idempotency_key=record.idempotency_key,
    )
    run_follow_up = AsyncMock()
    save_results = AsyncMock()
    mark_failed = AsyncMock(return_value=True)

    monkeypatch.setattr(
        internal_wake_jobs,
        "mark_processing",
        AsyncMock(side_effect=make_batch_job_ownership),
    )
    monkeypatch.setattr(internal_wake_jobs, "save_results", save_results)
    monkeypatch.setattr(internal_wake_jobs, "mark_failed", mark_failed)
    monkeypatch.setattr(GoalService, "get_continuation_request_record", AsyncMock(return_value=record))
    monkeypatch.setattr(
        "agentflow_core.agents.goal_continuation_runner.run_goal_wake_follow_up",
        run_follow_up,
    )

    await processor_module.process_goal_continuation_follow_up_job(
        tenant_id="tenant_a",
        job_id=job_id,
        continuation_id=record.continuation_id,
        idempotency_key=record.idempotency_key,
        user_id=canonical_test_user_id("svc|workflow"),
    )

    run_follow_up.assert_not_awaited()
    save_results.assert_awaited_once()
    mark_failed.assert_awaited_once()
    assert "does not match the goal owner" in mark_failed.await_args.args[1]
