from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch
from uuid import UUID

import pytest

from agentflow_core.agent_registry_errors import AgentRegistryUnavailable
from agentflow_core.artifacts.follow_up import ARTIFACT_ACTION_FOLLOW_UP_OPERATION
from agentflow_core.batch.goal_continuation_jobs import GOAL_CONTINUATION_FOLLOW_UP_OPERATION
from agentflow_core.batch.goal_progress_jobs import GOAL_PROGRESS_FOLLOW_UP_OPERATION
from agentflow_core.batch.goal_timer_jobs import GOAL_TIMER_OPERATION
from agentflow_core.batch.job_store import SubmittedProviderJobClaim
from agentflow_core.batch.provider_batches import ProviderBatchError
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.evals import run_job as evaluation_run_job
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.execution.model_policy_snapshot import require_runtime_model_policy_overlay
from agentflow_core.execution.runtime_budget_snapshot import require_runtime_budget_context
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot, require_runtime_scope_snapshot
from agentflow_core.observability.metrics import MetricsClient
from agentflow_core.workers.batch_capacity import BatchJobBackgroundCapacity
from agentflow_core.workers.batch_worker import (
    BatchJobWorker,
    _request_payload_from_job,
    batch_worker_poll_interval_seconds,
)
from tests.fixtures.batch_jobs import make_provider_poll_ownership
from tests.fixtures.process_settings import configure_process_settings, reset_process_settings


@contextmanager
def _recorded_metrics() -> Iterator[SimpleNamespace]:
    """Record the counters and histograms the worker emits through the public metrics client."""
    with (
        patch.object(MetricsClient, "increment") as increment,
        patch.object(MetricsClient, "histogram") as histogram,
    ):
        yield SimpleNamespace(increment=increment, histogram=histogram)


def test_batch_worker_uses_short_configurable_poll_interval(monkeypatch):
    reset_process_settings(monkeypatch, "BATCH_WORKER_POLL_INTERVAL_SECONDS")
    assert batch_worker_poll_interval_seconds() == 2.0

    configure_process_settings(monkeypatch, BATCH_WORKER_POLL_INTERVAL_SECONDS="0.25")
    assert batch_worker_poll_interval_seconds() == 0.25
    configure_process_settings(monkeypatch, BATCH_WORKER_POLL_INTERVAL_SECONDS="0.1")
    assert batch_worker_poll_interval_seconds() == 0.1


@pytest.mark.parametrize("value", ["0", "-1", "0.05", "nan", "inf", "-inf", "not-a-number"])
def test_batch_worker_rejects_invalid_poll_intervals(monkeypatch, value: str):

    with pytest.raises(ValueError, match="BATCH_WORKER_POLL_INTERVAL_SECONDS"):
        configure_process_settings(monkeypatch, BATCH_WORKER_POLL_INTERVAL_SECONDS=value)


def test_batch_worker_ignores_config_only_model_projection_so_legacy_job_fails_closed() -> None:
    request_payload = _request_payload_from_job(
        {"request_payload": {"operation": "goal_continuation_follow_up", "model_policy_overlay": None}},
        {"operation": "goal_continuation_follow_up"},
    )

    assert "model_policy_overlay" not in request_payload
    with pytest.raises(ValueError, match="missing model_policy_overlay"):
        require_runtime_model_policy_overlay(request_payload, owner="legacy test job")
    with pytest.raises(ValueError, match="missing budget_context"):
        require_runtime_budget_context(request_payload, owner="legacy test job")
    with pytest.raises(ValueError, match="missing runtime_scope_snapshot"):
        require_runtime_scope_snapshot(request_payload, owner="legacy test job")


def test_batch_worker_forwards_only_the_persisted_budget_snapshot() -> None:
    budget_context = tenant_budget_context("original-funder")
    payload = _request_payload_from_job(
        {"request_payload": {"operation": "goal_check_now"}},
        {
            "operation": "goal_check_now",
            "budget_context": budget_context.model_dump(mode="json", by_alias=True),
        },
    )

    assert require_runtime_budget_context(payload, owner="test job") == budget_context

    with pytest.raises(ValueError, match="conflicts with job metadata"):
        _request_payload_from_job(
            {"request_payload": {"budget_context": {"provider": "forged"}}},
            {"budget_context": budget_context.model_dump(mode="json", by_alias=True)},
        )


def test_batch_worker_forwards_only_the_persisted_runtime_scope_snapshot() -> None:
    scope = RuntimeScopeSnapshot(
        runtime_provider="bridge",
        runtime_scope_path=({"provider": "bridge", "scopeType": "account", "scopeId": "account-a"},),
        runtime_effective_config={"settings": {"model": {"selectedChatAgentId": "agent-a"}}},
        runtime_context={"provider": "bridge"},
    )
    payload = _request_payload_from_job(
        {"request_payload": {"operation": "tool_async"}},
        {"operation": "tool_async", "runtime_scope_snapshot": scope.to_payload()},
    )

    assert require_runtime_scope_snapshot(payload, owner="test job") == scope
    with pytest.raises(ValueError, match="conflicts with job metadata"):
        _request_payload_from_job(
            {"request_payload": {"runtime_scope_snapshot": None}},
            {"runtime_scope_snapshot": scope.to_payload()},
        )


async def test_batch_worker_strips_trusted_scope_metadata_before_slack_request_validation(monkeypatch):
    from pydantic import ValidationError

    from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
    from agentflow_core.slack.turn_job import SlackTurnJob

    worker = BatchJobWorker(tenant="tenant_a")
    request = SlackTurnJob(
        bot_id=UUID("00000000-0000-4000-8000-000000000001"),
        kind="event",
        payload={
            "type": "event_callback",
            "team_id": "T1",
            "event_id": "Ev1",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D1",
                "user": "U1",
                "text": "hi",
                "ts": "1.0",
            },
        },
        linked_principal_id="auth0|slack-user",
    )
    request_payload = request.model_dump(mode="json")
    snapshot = RuntimeScopeSnapshot(
        runtime_provider="directory",
        runtime_scope_path=({"provider": "directory", "scopeType": "account", "scopeId": "account-a"},),
        runtime_effective_config={},
        runtime_context={},
    )
    dispatched: dict[str, object] = {}
    slack_dispatcher = SimpleNamespace(dispatch_event_callback=AsyncMock(return_value=None))
    slack_links = SimpleNamespace(
        find_user_link_by_slack_user=AsyncMock(return_value=SimpleNamespace(principal_id="auth0|slack-user"))
    )
    monkeypatch.setattr(worker, "_dispatch_background_job", lambda **kwargs: dispatched.update(kwargs) or True)
    job = {
        "id": "slack-turn-1",
        "claim_generation": 0,
        "created_by_user_id": None,
        "metadata": {
            "operation": "slack_turn",
            "config": request_payload,
            "runtime_scope_snapshot": snapshot.to_payload(),
        },
    }

    async def run_operation(operation, _ownership):
        await operation

    with (
        patch("agentflow_core.slack.jobs.mark_processing", new=AsyncMock(return_value=object())),
        patch("agentflow_core.slack.turn_job.get_slack_integration_service", return_value=slack_links),
        patch("agentflow_core.slack.jobs.get_slack_http_dispatcher", return_value=slack_dispatcher),
        patch("agentflow_core.slack.jobs.run_with_processing_lease", new=AsyncMock(side_effect=run_operation)),
        patch("agentflow_core.slack.jobs.mark_failed", new=AsyncMock()),
        patch("agentflow_core.slack.jobs.mark_completed", new=AsyncMock()),
    ):
        await worker._process_job(job)
        await dispatched["awaitable_factory"]()

    slack_dispatcher.dispatch_event_callback.assert_awaited_once_with(request_payload["payload"], "tenant_a")
    with pytest.raises(ValidationError, match="runtime_scope_snapshot"):
        SlackTurnJob.model_validate(request_payload | {"runtime_scope_snapshot": snapshot.to_payload()})


@pytest.mark.parametrize("recovered", [(0, 0), (2, 3)])
async def test_batch_worker_polls_pending_jobs_with_tenant_scope(recovered):
    worker = BatchJobWorker(tenant="tenant_a")

    with (
        patch(
            "agentflow_core.workers.batch_worker.recover_stale_batch_jobs",
            new=AsyncMock(return_value=recovered[0]),
        ) as recover_batch_mock,
        patch(
            "agentflow_core.workers.batch_worker.recover_stale_async_jobs",
            new=AsyncMock(return_value=recovered[1]),
        ) as recover_async_mock,
        patch(
            "agentflow_core.workers.batch_worker.claim_submitted_provider_jobs",
            new=AsyncMock(return_value=[]),
        ) as claim_submitted_provider_jobs_mock,
        patch(
            "agentflow_core.workers.batch_worker.get_pending_jobs",
            new=AsyncMock(return_value=[]),
        ) as get_pending_jobs_mock,
        _recorded_metrics() as metrics,
    ):
        await worker.poll()

    recover_batch_mock.assert_awaited_once_with()
    recover_async_mock.assert_awaited_once_with(tenant_id="tenant_a")
    claim_submitted_provider_jobs_mock.assert_awaited_once_with()
    get_pending_jobs_mock.assert_awaited_once_with(include_request_payload=False, prefer_interactive=True)
    recovery_events = [
        event for event in metrics.increment.call_args_list if event.args[0] == "worker.batch.stale_jobs_recovered"
    ]
    assert recovery_events == (
        [call("worker.batch.stale_jobs_recovered", value=5, tags=["tenant:tenant_a"])] if recovered == (2, 3) else []
    )
    metrics.histogram.assert_not_called()


@pytest.mark.parametrize("oldest_age_seconds", [120, -5])
async def test_batch_worker_dispatches_pending_jobs_and_records_queue_age(oldest_age_seconds):
    worker = BatchJobWorker(tenant="tenant_a")
    now = datetime(2026, 11, 8, 12, tzinfo=timezone.utc)
    pending = [
        {"id": "job_1", "created_at": now - timedelta(seconds=oldest_age_seconds)},
        {"id": "job_2", "created_at": now + timedelta(seconds=10)},
    ]
    call_order: list[str] = []

    async def _process_job(_job):
        call_order.append("process_job")

    with (
        patch("agentflow_core.workers.batch_worker.recover_stale_batch_jobs", new=AsyncMock(return_value=0)),
        patch("agentflow_core.workers.batch_worker.recover_stale_async_jobs", new=AsyncMock(return_value=0)),
        patch("agentflow_core.workers.batch_worker.claim_submitted_provider_jobs", new=AsyncMock(return_value=[])),
        patch("agentflow_core.workers.batch_worker.get_pending_jobs", new=AsyncMock(return_value=pending)),
        patch("agentflow_core.workers.batch_worker.utc_now_aware", return_value=now),
        _recorded_metrics() as metrics,
        patch.object(worker, "_process_job", new=AsyncMock(side_effect=_process_job)),
    ):
        await worker.poll()

    assert call_order == ["process_job", "process_job"]
    metrics.histogram.assert_called_once_with(
        "worker.batch.oldest_queue_age_ms",
        max(0, oldest_age_seconds) * 1000.0,
        tags=["tenant:tenant_a"],
    )


async def test_batch_worker_passes_agent_lab_funding_and_policy_projection():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "job_agent_lab_recommendation",
        "created_by_user_id": None,
        "claim_generation": 0,
        "metadata": {
            "operation": "agent_lab_recommendation",
            "budget_context": {"provider": "tenant", "tenant_id": "tenant_a"},
            "model_policy_overlay": {
                "allowed_models": ["openai/gpt-5.4-mini"],
                "disabled_providers": [],
                "disabled_models": [],
            },
            "config": {"session_id": "lab-session", "attempt_id": "attempt-1"},
        },
    }

    with (
        patch("agentflow_core.workers.agent_lab_recommendation_jobs.process_agent_lab_recommendation_job") as process,
        patch.object(worker, "_dispatch_background_job", return_value=True) as dispatch,
    ):
        await worker._process_job(job)
        await dispatch.call_args.kwargs["awaitable_factory"]()

    process.assert_awaited_once_with(
        job_id="job_agent_lab_recommendation",
        request_payload={
            "session_id": "lab-session",
            "attempt_id": "attempt-1",
            "model_policy_overlay": job["metadata"]["model_policy_overlay"],
        },
        tenant_id="tenant_a",
        budget_context=job["metadata"]["budget_context"],
    )


async def test_batch_worker_continues_after_provider_poll_failure():
    worker = BatchJobWorker(tenant="tenant_a")
    submitted_claims = [
        SubmittedProviderJobClaim(
            job={"id": job_id},
            ownership=make_provider_poll_ownership(job_id),
        )
        for job_id in ("submitted_1", "submitted_2")
    ]

    with (
        patch(
            "agentflow_core.workers.batch_worker.recover_stale_batch_jobs",
            new=AsyncMock(return_value=0),
        ),
        patch(
            "agentflow_core.workers.batch_worker.recover_stale_async_jobs",
            new=AsyncMock(return_value=0),
        ),
        patch(
            "agentflow_core.workers.batch_worker.claim_submitted_provider_jobs",
            new=AsyncMock(return_value=submitted_claims),
        ),
        patch.object(
            worker,
            "_poll_provider_job",
            new=AsyncMock(side_effect=[RuntimeError("poll failed"), None]),
        ) as poll_provider_mock,
        patch(
            "agentflow_core.workers.batch_worker.get_pending_jobs",
            new=AsyncMock(return_value=[]),
        ) as get_pending_jobs_mock,
    ):
        await worker.poll()

    assert poll_provider_mock.await_count == 2
    get_pending_jobs_mock.assert_awaited_once_with(include_request_payload=False, prefer_interactive=True)


async def test_batch_worker_marks_failed_when_dispatch_raises():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "job_123",
        "claim_generation": 0,
        "created_by_user_id": None,
        "request_payload": {"operation": "classify"},
        "metadata": {"operation": "classify"},
    }

    with (
        patch(
            "agentflow_core.workers.batch_worker.process_batch_job",
            new=AsyncMock(side_effect=ProviderBatchError("dispatch failed")),
        ),
        patch(
            "agentflow_core.workers.batch_worker.fail_queued_job_if_generation",
            new=AsyncMock(return_value=True),
        ) as fail_queued_mock,
    ):
        await worker._process_job(job)
        await asyncio.gather(*worker._async_job_tasks.values())

    fail_queued_mock.assert_awaited_once_with(job_id="job_123", claim_generation=0, error="dispatch failed")


async def test_batch_worker_dispatches_goal_continuation_from_metadata_config():
    worker = BatchJobWorker(tenant="tenant_a")
    request_payload = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "continuation_id": "gcont_1",
        "goal_id": "goal_1",
        "idempotency_key": "wake_1",
    }

    with patch("agentflow_core.workers.batch_worker.process_async_job", new=AsyncMock()) as process_async_mock:
        await worker._process_job(
            {
                "id": "job_goal_1",
                "claim_generation": 0,
                "created_by_user_id": "user_goal_owner",
                "metadata": {
                    "operation": GOAL_CONTINUATION_FOLLOW_UP_OPERATION,
                    "tenant_id": "tenant_a",
                    "config": request_payload,
                },
            }
        )
        await worker._async_job_tasks["job_goal_1"]

    process_async_mock.assert_awaited_once_with(
        job_id="job_goal_1",
        request_payload={
            **request_payload,
            "operation": GOAL_CONTINUATION_FOLLOW_UP_OPERATION,
        },
        tenant_id="tenant_a",
        user_id="user_goal_owner",
    )


async def test_batch_worker_logs_when_recovery_mark_failed_raises():
    worker = BatchJobWorker(tenant="tenant_a")
    with (
        patch(
            "agentflow_core.workers.batch_worker.fail_queued_job_if_generation",
            new=AsyncMock(side_effect=RuntimeError("write failed")),
        ) as fail_queued_mock,
        patch("agentflow_core.workers.batch_worker.logger.error") as logger_error_mock,
        patch.object(MetricsClient, "increment") as metrics_increment_mock,
    ):
        await worker._mark_dispatch_failed("job_123", "dispatch failed", 0, None)

    fail_queued_mock.assert_awaited_once_with(job_id="job_123", claim_generation=0, error="dispatch failed")
    logger_error_mock.assert_called_once()
    metrics_increment_mock.assert_called_once_with(
        "worker.batch.mark_failed_recovery_failed",
        tags=["tenant:tenant_a", "stage:fail_queued_generation"],
    )


async def test_batch_worker_does_not_fail_a_newer_queued_generation():
    worker = BatchJobWorker(tenant="tenant_a")
    with (
        patch(
            "agentflow_core.workers.batch_worker.fail_queued_job_if_generation",
            new=AsyncMock(return_value=False),
        ) as fail_queued_mock,
        patch("agentflow_core.workers.batch_worker.logger.info") as logger_info,
    ):
        await worker._mark_dispatch_failed("job_123", "stale failure", 4, None)

    fail_queued_mock.assert_awaited_once_with(
        job_id="job_123",
        claim_generation=4,
        error="stale failure",
    )
    assert logger_info.call_args.kwargs["event"] == "batch_job_preclaim_failure_stale"


async def test_batch_worker_marks_registry_unavailable_dispatch_failure():
    worker = BatchJobWorker(tenant="tenant_a")

    async def _registry_unavailable():
        raise AgentRegistryUnavailable("registry offline", operation="get_agent_by_id", agent_id="agent_db_1")

    with (
        patch(
            "agentflow_core.workers.batch_worker.fail_queued_job_if_generation",
            new=AsyncMock(return_value=True),
        ) as fail_queued_mock,
        patch("agentflow_core.workers.batch_worker.logger.error") as logger_error_mock,
    ):
        await worker._run_background_job("job_async_123", "tool_async", _registry_unavailable, 0, None)

    fail_queued_mock.assert_awaited_once_with(job_id="job_async_123", claim_generation=0, error="registry offline")
    logger_error_mock.assert_called_once()


async def test_batch_worker_dispatches_completion_without_blocking_other_tenant_work(monkeypatch):
    capacity = BatchJobBackgroundCapacity(2)
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    other = BatchJobWorker(tenant="tenant_b", background_capacity=capacity)
    started, finish, other_ran = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def process_completion(**kwargs):
        if kwargs["job_id"] == "slow":
            started.set()
            await finish.wait()
        else:
            other_ran.set()

    monkeypatch.setattr("agentflow_core.workers.batch_worker.process_batch_job", process_completion)
    job = {
        "id": "slow",
        "claim_generation": 0,
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"operation": "run", "items": [{"content": "hello"}]},
        "metadata": {"operation": "run"},
    }
    await asyncio.wait_for(worker._process_job(job), timeout=0.1)
    await started.wait()
    await other._process_job({**job, "id": "other"})
    await asyncio.wait_for(other_ran.wait(), timeout=0.1)
    assert capacity.active_count <= 2
    finish.set()
    await asyncio.gather(*worker._async_job_tasks.values(), *other._async_job_tasks.values())


async def test_batch_worker_dispatches_completion_job_without_an_operation(monkeypatch):
    """A completion batch from /batches/upload stores ``operation: null``; it must still be admitted and run."""
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    process_completion = AsyncMock()
    monkeypatch.setattr("agentflow_core.workers.batch_worker.process_batch_job", process_completion)
    job = {
        "id": "upload",
        "claim_generation": 0,
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"items": [{"content": "hello"}]},
        "metadata": {"operation": None},
    }

    await worker._process_job(job)
    await asyncio.gather(*worker._async_job_tasks.values())

    process_completion.assert_awaited_once()
    assert process_completion.await_args.kwargs["job_id"] == "upload"
    assert capacity.active_count == 0


async def test_batch_worker_dispatches_async_jobs_to_async_processor():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "job_async_123",
        "claim_generation": 0,
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"tool_name": "search_web"},
        "metadata": {"operation": "tool_async"},
    }

    with (
        patch(
            "agentflow_core.workers.batch_worker.process_async_job",
            new=AsyncMock(return_value=None),
        ) as process_async_mock,
        patch(
            "agentflow_core.workers.batch_worker.process_batch_job",
            new=AsyncMock(return_value=None),
        ) as process_batch_mock,
    ):
        await worker._process_job(job)
        # process_async_job is dispatched via asyncio.create_task (fire-and-forget),
        # so we need to let the event loop run the task before asserting.
        await asyncio.sleep(0)

    process_async_mock.assert_awaited_once_with(
        job_id="job_async_123",
        request_payload={"tool_name": "search_web", "operation": "tool_async"},
        tenant_id="tenant_a",
        user_id="auth0|user_123",
    )
    process_batch_mock.assert_not_awaited()


@pytest.mark.parametrize("operation", ["kb_refresh", "kb_reindex"])
async def test_batch_worker_dispatches_kb_index_jobs_with_bounded_background_ownership(operation):
    worker = BatchJobWorker(tenant="tenant_a")
    job_id = f"{operation}_job_123"
    job = {
        "id": job_id,
        "claim_generation": 0,
        "created_by_user_id": "auth0|user_123",
        "metadata": {
            "operation": operation,
            "config": {"kb_id": "00000000-0000-0000-0000-000000000001", "force": True},
        },
    }

    with patch(
        "agentflow_core.workers.batch_worker.process_kb_index_job",
        new=AsyncMock(return_value=None),
    ) as process_index_mock:
        await worker._process_job(job)
        await asyncio.sleep(0)

    process_index_mock.assert_awaited_once_with(
        job_id=job_id,
        request_payload={"kb_id": "00000000-0000-0000-0000-000000000001", "force": True},
        tenant_id="tenant_a",
        operation=operation,
    )
    assert job_id in worker._async_job_tasks
    worker._reap_finished_tasks()


async def test_batch_worker_dispatches_goal_continuation_jobs_to_async_processor():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "goal_continuation_job_123",
        "claim_generation": 0,
        "created_by_user_id": "svc|workflow",
        "request_payload": {
            "conversation_id": "conv_1",
            "continuation_id": "gcont_1",
            "idempotency_key": "wake_1",
        },
        "metadata": {"operation": "goal_continuation_follow_up"},
    }

    with (
        patch(
            "agentflow_core.workers.batch_worker.process_async_job",
            new=AsyncMock(return_value=None),
        ) as process_async_mock,
        patch(
            "agentflow_core.workers.batch_worker.process_batch_job",
            new=AsyncMock(return_value=None),
        ) as process_batch_mock,
    ):
        await worker._process_job(job)
        await asyncio.sleep(0)

    process_async_mock.assert_awaited_once_with(
        job_id="goal_continuation_job_123",
        request_payload={
            "conversation_id": "conv_1",
            "continuation_id": "gcont_1",
            "idempotency_key": "wake_1",
            "operation": "goal_continuation_follow_up",
        },
        tenant_id="tenant_a",
        user_id="svc|workflow",
    )
    process_batch_mock.assert_not_awaited()


async def test_batch_worker_dispatches_goal_progress_jobs_to_async_processor():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "goal_progress_job_123",
        "claim_generation": 0,
        "created_by_user_id": "auth0|user_123",
        "request_payload": {
            "conversation_id": "conv_1",
            "goal_id": "goal_1",
            "goal_version": 4,
            "reason_key": "resumed",
        },
        "metadata": {"operation": GOAL_PROGRESS_FOLLOW_UP_OPERATION},
    }

    with (
        patch(
            "agentflow_core.workers.batch_worker.process_async_job",
            new=AsyncMock(return_value=None),
        ) as process_async_mock,
        patch(
            "agentflow_core.workers.batch_worker.process_batch_job",
            new=AsyncMock(return_value=None),
        ) as process_batch_mock,
    ):
        await worker._process_job(job)
        await asyncio.sleep(0)

    process_async_mock.assert_awaited_once_with(
        job_id="goal_progress_job_123",
        request_payload={
            "conversation_id": "conv_1",
            "goal_id": "goal_1",
            "goal_version": 4,
            "reason_key": "resumed",
            "operation": GOAL_PROGRESS_FOLLOW_UP_OPERATION,
        },
        tenant_id="tenant_a",
        user_id="auth0|user_123",
    )
    process_batch_mock.assert_not_awaited()


async def test_batch_worker_dispatches_goal_timers_to_async_processor():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "goal_timer_job_123",
        "claim_generation": 0,
        "created_by_user_id": "auth0|user_123",
        "request_payload": {
            "conversation_id": "conv_1",
            "goal_id": "goal_1",
            "continuation_id": "gcont_1",
            "branch_id": "system_recheck",
            "wake_reason": "system_recheck",
            "wake_payload": {"purpose": "System re-check", "root_call_id": "root_1"},
        },
        "metadata": {"operation": GOAL_TIMER_OPERATION},
    }

    with (
        patch(
            "agentflow_core.workers.batch_worker.process_async_job",
            new=AsyncMock(return_value=None),
        ) as process_async_mock,
        patch(
            "agentflow_core.workers.batch_worker.process_batch_job",
            new=AsyncMock(return_value=None),
        ) as process_batch_mock,
    ):
        await worker._process_job(job)
        await asyncio.sleep(0)

    process_async_mock.assert_awaited_once_with(
        job_id="goal_timer_job_123",
        request_payload={
            "conversation_id": "conv_1",
            "goal_id": "goal_1",
            "continuation_id": "gcont_1",
            "branch_id": "system_recheck",
            "wake_reason": "system_recheck",
            "wake_payload": {"purpose": "System re-check", "root_call_id": "root_1"},
            "operation": GOAL_TIMER_OPERATION,
        },
        tenant_id="tenant_a",
        user_id="auth0|user_123",
    )
    process_batch_mock.assert_not_awaited()


async def test_batch_worker_dispatches_artifact_goal_jobs_to_artifact_goal_processor():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "artifact_goal_job_123",
        "claim_generation": 0,
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"conversation_id": "conv_1"},
        "metadata": {"operation": ARTIFACT_ACTION_FOLLOW_UP_OPERATION},
    }

    with (
        patch(
            "agentflow_core.workers.batch_worker.process_artifact_goal_follow_up_job",
            new=AsyncMock(return_value=None),
        ) as process_artifact_goal_mock,
        patch(
            "agentflow_core.workers.batch_worker.process_batch_job",
            new=AsyncMock(return_value=None),
        ) as process_batch_mock,
    ):
        await worker._process_job(job)
        await asyncio.sleep(0)

    process_artifact_goal_mock.assert_awaited_once_with(
        job_id="artifact_goal_job_123",
        request_payload={
            "conversation_id": "conv_1",
            "operation": ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
        },
        tenant_id="tenant_a",
        user_id="auth0|user_123",
    )
    process_batch_mock.assert_not_awaited()


async def test_batch_worker_marks_async_dispatch_failure_terminal():
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    job = {
        "id": "job_async_123",
        "claim_generation": 0,
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"tool_name": "search_web"},
        "metadata": {"operation": "tool_async"},
    }

    with (
        patch(
            "agentflow_core.workers.batch_worker.process_async_job",
            new=AsyncMock(
                side_effect=AgentRegistryUnavailable(
                    "agent lookup failed",
                    operation="get_agent_by_id",
                    agent_id="agent_db_1",
                )
            ),
        ),
        patch(
            "agentflow_core.workers.batch_worker.fail_queued_job_if_generation",
            new=AsyncMock(return_value=True),
        ) as fail_queued,
    ):
        await worker._process_job(job)
        await worker._async_job_tasks["job_async_123"]

    fail_queued.assert_awaited_once_with(job_id="job_async_123", claim_generation=0, error="agent lookup failed")
    assert capacity.active_count == 0


async def test_batch_worker_terminalizes_unhandled_failure_before_processor_claim():
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    job = {
        "id": "job_async_123",
        "claim_generation": 7,
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"tool_name": "search_web"},
        "metadata": {"operation": "tool_async"},
    }

    with (
        patch(
            "agentflow_core.workers.batch_worker.process_async_job",
            new=AsyncMock(side_effect=RuntimeError("budget admission failed")),
        ),
        patch(
            "agentflow_core.workers.batch_worker.fail_queued_job_if_generation",
            new=AsyncMock(return_value=True),
        ) as fail_queued,
        patch("agentflow_core.workers.batch_worker.logger.error") as logger_error,
    ):
        await worker._process_job(job)
        await worker._async_job_tasks["job_async_123"]

    fail_queued.assert_awaited_once_with(job_id="job_async_123", claim_generation=7, error="budget admission failed")
    logger_error.assert_called_once()
    assert logger_error.call_args.kwargs["event"] == "batch_job_preclaim_unhandled"
    assert logger_error.call_args.kwargs["data"] == {
        "job_id": "job_async_123",
        "operation": "tool_async",
        "tenant": "tenant_a",
        "error_type": "RuntimeError",
    }
    assert capacity.active_count == 0


async def test_batch_worker_defers_async_job_when_process_capacity_is_full():
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    existing_lease = capacity.try_acquire(tenant="tenant_b", operation="tool_async")
    assert existing_lease is not None
    job = {
        "id": "job_async_123",
        "claim_generation": 0,
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"tool_name": "search_web"},
        "metadata": {"operation": "tool_async"},
    }

    with patch(
        "agentflow_core.workers.batch_worker.process_async_job",
        new=AsyncMock(return_value=None),
    ) as process_async_mock:
        await worker._process_job(job)

    process_async_mock.assert_not_awaited()
    assert capacity.waiting_tenants() == ("tenant_a",)
    existing_lease.release()


async def test_batch_worker_shutdown_cancels_background_tasks(monkeypatch):
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    started = asyncio.Event()
    producer_closed = False
    expired = []

    async def expire_stopped(**kwargs):
        assert producer_closed
        expired.append(kwargs)
        return True

    monkeypatch.setattr("agentflow_core.workers.batch_worker.expire_stopped_dispatch_claim", expire_stopped)

    async def _never_finishes(**_kwargs):
        nonlocal producer_closed
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            producer_closed = True

    job = {
        "id": "job_async_123",
        "claim_generation": 0,
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"tool_name": "search_web"},
        "metadata": {"operation": "tool_async"},
    }
    with patch("agentflow_core.workers.batch_worker.process_async_job", new=_never_finishes):
        await worker._process_job(job)
        await started.wait()
        task = worker._async_job_tasks["job_async_123"]

        await worker.shutdown_background_tasks(timeout_seconds=1)

    assert task.cancelled()
    assert worker._async_job_tasks == {}
    assert capacity.active_count == 0

    assert expired == [{"job_id": "job_async_123", "claim_generation": 1}]


async def test_batch_worker_passes_eval_budget_without_hydrating_work_items(monkeypatch):
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "evaluation_job_123",
        "claim_generation": 0,
        "created_by_user_id": "auth0|user_123",
        "metadata": {
            "operation": "evaluation_run",
            "config": {"run_id": "eval_123", "principal": {"user_id": "auth0|user_123"}},
            "budget_context": {"provider": "contoso"},
        },
    }
    dispatched: dict[str, object] = {}
    process_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(evaluation_run_job.evaluation_run_processor_slot, "value", process_mock)

    def capture_dispatch(**kwargs):
        dispatched.update(kwargs)
        return True

    monkeypatch.setattr(worker, "_dispatch_background_job", capture_dispatch)

    await worker._process_job(job)
    await dispatched["awaitable_factory"]()

    assert dispatched["operation"] == "evaluation_run"
    process_mock.assert_awaited_once_with(
        job_id="evaluation_job_123",
        request_payload={"run_id": "eval_123", "principal": {"user_id": "auth0|user_123"}},
        budget_context={"provider": "contoso"},
        tenant_id="tenant_a",
        user_id="auth0|user_123",
    )


@pytest.mark.parametrize("generation_is_current", [True, False])
async def test_eval_preclaim_failure_is_terminalized_by_the_run_service(monkeypatch, generation_is_current):
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "evaluation_job_456",
        "claim_generation": 7,
        "created_by_user_id": "auth0|user_123",
        "metadata": {
            "operation": "evaluation_run",
            "config": {"run_id": "eval_456", "principal": {"user_id": "auth0|user_123"}},
            "budget_context": {"provider": "contoso"},
        },
    }
    process_mock = AsyncMock(side_effect=ValueError("invalid persisted payload"))
    fail_run_mock = AsyncMock(return_value=generation_is_current)
    monkeypatch.setattr(evaluation_run_job.evaluation_run_processor_slot, "value", process_mock)
    monkeypatch.setattr(EvaluationRunService, "fail_run", fail_run_mock)

    with patch(
        "agentflow_core.workers.batch_worker.fail_queued_job_if_generation",
        new=AsyncMock(),
    ) as fail_queued_mock:
        await worker._process_job(job)
        await asyncio.sleep(0)
        await worker._async_job_tasks[job["id"]]

    fail_queued_mock.assert_not_awaited()
    fail_run_mock.assert_awaited_once()
    assert fail_run_mock.await_args.kwargs == {
        "run_id": "eval_456",
        "job_id": "evaluation_job_456",
        "error": "invalid persisted payload",
        "failed_claim_generation": 7,
    }


@pytest.mark.parametrize(
    ("processor_name", "arguments"),
    [
        ("process_goal_check_now_job", {"job_id": "goal-preclaim", "goal_id": "goal_1", "expected_goal_version": 1}),
        (
            "process_goal_progress_follow_up_job",
            {
                "job_id": "goal-preclaim",
                "goal_id": "goal_1",
                "goal_version": 1,
                "reason_key": "test",
                "user_id": "user_1",
            },
        ),
        (
            "process_goal_continuation_follow_up_job",
            {"job_id": "goal-preclaim", "continuation_id": "cont_1", "idempotency_key": "wake_1", "user_id": "user_1"},
        ),
        (
            "process_goal_start_follow_up_job",
            {
                "job_id": "goal-preclaim",
                "goal_id": "goal_1",
                "conversation_run_id": "run_1",
                "root_call_id": "root_1",
                "user_id": "user_1",
            },
        ),
    ],
)
async def test_goal_claim_failure_reaches_worker_and_terminalizes_exact_queued_generation(
    monkeypatch, processor_name, arguments
):
    from agentflow_core.workers import agent_jobs as processor

    failure = ValueError("invalid persisted claim configuration")
    from agentflow_core.batch import internal_wake_jobs

    arguments = {"user_id": "user_1", **arguments, "tenant_id": "tenant_a"}
    monkeypatch.setattr(internal_wake_jobs, "mark_processing", AsyncMock(side_effect=failure))
    terminalize = AsyncMock(return_value=True)
    monkeypatch.setattr("agentflow_core.workers.batch_worker.fail_queued_job_if_generation", terminalize)
    worker = BatchJobWorker(tenant="tenant_a")
    await worker._run_background_job(
        "goal-preclaim",
        "goal_wake",
        lambda: getattr(processor, processor_name)(**arguments),
        7,
        None,
    )
    terminalize.assert_awaited_once_with(
        job_id="goal-preclaim",
        claim_generation=7,
        error="invalid persisted claim configuration",
    )


async def test_shutdown_deadline_keeps_claim_until_cancelled_producer_finishes(monkeypatch):
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=BatchJobBackgroundCapacity(1))
    started, finish = asyncio.Event(), asyncio.Event()
    expire = AsyncMock(return_value=True)
    monkeypatch.setattr("agentflow_core.workers.batch_worker.expire_stopped_dispatch_claim", expire)

    async def producer():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await finish.wait()
            raise

    assert worker._dispatch_background_job(
        job_id="owned", operation="tool_async", awaitable_factory=producer, claim_generation=2
    )
    await started.wait()
    await asyncio.wait_for(worker.shutdown_background_tasks(timeout_seconds=0.001), timeout=0.1)
    expire.assert_not_awaited()
    task = worker._async_job_tasks["owned"]
    assert not task.done()
    finish.set()
    await asyncio.gather(task, return_exceptions=True)
    expire.assert_awaited_once_with(job_id="owned", claim_generation=3)


async def test_capacity_blocked_deferral_retains_a_cancellable_cooldown(monkeypatch):
    from agentflow_core.database.errors import DatabaseBusyError

    failure = DatabaseBusyError(scope="registry", retry_after_seconds=3)
    defer = AsyncMock(side_effect=failure)
    terminalize = AsyncMock()
    cooldown_started = asyncio.Event()

    async def cooldown(seconds):
        assert seconds == 3
        cooldown_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("agentflow_core.workers.batch_worker.defer_queued_job_if_generation", defer)
    monkeypatch.setattr("agentflow_core.workers.batch_worker.fail_queued_job_if_generation", terminalize)
    monkeypatch.setattr("agentflow_core.workers.batch_worker.asyncio.sleep", cooldown)
    worker = BatchJobWorker(tenant="tenant_a")
    task = asyncio.create_task(
        worker._run_background_job("wake", "child_message_wake", AsyncMock(side_effect=failure), 7, None)
    )
    await asyncio.wait_for(cooldown_started.wait(), timeout=1)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    defer.assert_awaited_once_with(job_id="wake", claim_generation=7, delay_seconds=3)
    terminalize.assert_not_awaited()
