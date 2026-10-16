from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from app.asgi import app
from app.endpoints import evals
from app.endpoints.shared import set_agent_registry
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.agents.shared_registry import get_agent_registry
from framework.artifacts.follow_up import ARTIFACT_ACTION_FOLLOW_UP_OPERATION
from framework.batch.job_store import SubmittedProviderJobClaim
from framework.batch.provider_batches import ProviderBatchError
from framework.budget import budget_context_scope, get_current_budget_context, tenant_budget_context
from framework.context.tool_context import get_auth_principal
from framework.database.connection import get_current_tenant
from framework.services.goal_continuation_jobs import GOAL_CONTINUATION_FOLLOW_UP_OPERATION
from framework.services.goal_continuation_reconciliation import GoalContinuationReconciliationResult
from framework.services.goal_progress_jobs import GOAL_PROGRESS_FOLLOW_UP_OPERATION
from framework.services.goal_timer_jobs import GOAL_TIMER_OPERATION
from framework.workers.batch_capacity import BatchJobBackgroundCapacity
from framework.workers.batch_worker import (
    CLI_DEFAULT_BATCH_WORKER_POLL_INTERVAL_SECONDS,
    DEFAULT_BATCH_WORKER_POLL_INTERVAL_SECONDS,
    BatchJobWorker,
    SingleBatchJobWorker,
    _build_arg_parser,
    _run_single_batch_job,
    batch_worker_poll_interval_seconds,
)
from tests.fixtures.batch_jobs import make_provider_poll_ownership


def test_batch_worker_uses_short_configurable_poll_interval(monkeypatch):
    monkeypatch.delenv("BATCH_WORKER_POLL_INTERVAL_SECONDS", raising=False)
    worker = BatchJobWorker(tenant="tenant_a")
    assert worker.poll_interval == DEFAULT_BATCH_WORKER_POLL_INTERVAL_SECONDS

    monkeypatch.setenv("BATCH_WORKER_POLL_INTERVAL_SECONDS", "0.25")
    worker = BatchJobWorker(tenant="tenant_a")
    assert worker.poll_interval == 0.25
    assert batch_worker_poll_interval_seconds() == 0.25


@pytest.mark.parametrize("value", ["0", "0.05", "nan", "inf", "not-a-number"])
def test_batch_worker_rejects_invalid_poll_intervals(monkeypatch, value: str):
    monkeypatch.setenv("BATCH_WORKER_POLL_INTERVAL_SECONDS", value)

    with pytest.raises(ValueError, match="finite number greater than or equal to 0.1"):
        batch_worker_poll_interval_seconds()


def test_batch_worker_cli_preserves_legacy_poll_interval_default(monkeypatch):
    monkeypatch.delenv("BATCH_WORKER_POLL_INTERVAL_SECONDS", raising=False)
    args = _build_arg_parser().parse_args([])

    assert args.poll_interval == CLI_DEFAULT_BATCH_WORKER_POLL_INTERVAL_SECONDS
    assert args.poll_interval == 10.0


@pytest.mark.asyncio
async def test_batch_worker_polls_pending_jobs_with_tenant_scope():
    worker = BatchJobWorker(tenant="tenant_a")
    with (
        patch(
            "framework.workers.batch_worker.recover_stale_batch_jobs",
            new=AsyncMock(return_value=0),
        ) as recover_batch_mock,
        patch(
            "framework.workers.batch_worker.recover_stale_async_jobs",
            new=AsyncMock(return_value=0),
        ) as recover_async_mock,
        patch(
            "framework.workers.batch_worker.reconcile_stale_goal_continuations",
            new=AsyncMock(return_value=GoalContinuationReconciliationResult(scanned=0, closed=0, reassessed=0)),
        ) as reconcile_mock,
        patch(
            "framework.workers.batch_worker.claim_submitted_provider_jobs",
            new=AsyncMock(return_value=[]),
        ) as claim_submitted_provider_jobs_mock,
        patch(
            "framework.workers.batch_worker.get_pending_jobs",
            new=AsyncMock(return_value=[]),
        ) as get_pending_jobs_mock,
    ):
        await worker.poll()

    recover_batch_mock.assert_awaited_once_with(tenant_id="tenant_a")
    recover_async_mock.assert_awaited_once_with(tenant_id="tenant_a")
    reconcile_mock.assert_awaited_once_with()
    claim_submitted_provider_jobs_mock.assert_awaited_once_with(tenant_id="tenant_a")
    get_pending_jobs_mock.assert_awaited_once_with(tenant_id="tenant_a", include_request_payload=False)


@pytest.mark.asyncio
async def test_batch_worker_dispatches_pending_jobs_before_goal_reconciliation():
    worker = BatchJobWorker(tenant="tenant_a")
    call_order: list[str] = []

    async def _process_job(_job):
        call_order.append("process_job")

    async def _reconcile():
        call_order.append("reconcile")
        return GoalContinuationReconciliationResult(scanned=0, closed=0, reassessed=0)

    with (
        patch("framework.workers.batch_worker.recover_stale_batch_jobs", new=AsyncMock(return_value=0)),
        patch("framework.workers.batch_worker.recover_stale_async_jobs", new=AsyncMock(return_value=0)),
        patch(
            "framework.workers.batch_worker.reconcile_stale_goal_continuations",
            new=AsyncMock(side_effect=_reconcile),
        ),
        patch("framework.workers.batch_worker.claim_submitted_provider_jobs", new=AsyncMock(return_value=[])),
        patch(
            "framework.workers.batch_worker.get_pending_jobs",
            new=AsyncMock(return_value=[{"id": "job_1", "created_at": datetime.now(timezone.utc)}]),
        ),
        patch.object(worker, "_process_job", new=AsyncMock(side_effect=_process_job)),
    ):
        await worker.poll()

    assert call_order == ["process_job", "reconcile"]


@pytest.mark.asyncio
async def test_batch_worker_defers_agent_lab_recommendation_until_model_catalog_is_ready():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "job_agent_lab_recommendation",
        "metadata": {"operation": "agent_lab_recommendation"},
    }

    with (
        patch("framework.workers.batch_worker.is_model_catalog_ready", return_value=False),
        patch("framework.workers.batch_worker.is_initial_catalog_refresh_complete", return_value=False),
        patch.object(worker, "_dispatch_background_job") as dispatch_mock,
    ):
        await worker._process_job(job)

    dispatch_mock.assert_not_called()


@pytest.mark.asyncio
async def test_batch_worker_does_not_strand_agent_lab_job_after_catalog_attempt():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "job_agent_lab_recommendation",
        "metadata": {"operation": "agent_lab_recommendation"},
    }

    with (
        patch("framework.workers.batch_worker.is_model_catalog_ready", return_value=False),
        patch("framework.workers.batch_worker.is_initial_catalog_refresh_complete", return_value=True),
        patch.object(worker, "_dispatch_background_job", return_value=True) as dispatch_mock,
    ):
        await worker._process_job(job)

    dispatch_mock.assert_called_once()


@pytest.mark.asyncio
async def test_batch_worker_respects_goal_reconciliation_interval_without_pending_jobs():
    worker = BatchJobWorker(tenant="tenant_a")
    worker._goal_reconcile_interval_seconds = 60

    with (
        patch("framework.workers.batch_worker.recover_stale_batch_jobs", new=AsyncMock(return_value=0)),
        patch("framework.workers.batch_worker.recover_stale_async_jobs", new=AsyncMock(return_value=0)),
        patch(
            "framework.workers.batch_worker.reconcile_stale_goal_continuations",
            new=AsyncMock(return_value=GoalContinuationReconciliationResult(scanned=0, closed=0, reassessed=0)),
        ) as reconcile_mock,
        patch("framework.workers.batch_worker.claim_submitted_provider_jobs", new=AsyncMock(return_value=[])),
        patch("framework.workers.batch_worker.get_pending_jobs", new=AsyncMock(return_value=[])),
        patch("framework.workers.batch_worker.time.monotonic", side_effect=[100.0, 100.0, 110.0]),
    ):
        await worker.poll()
        await worker.poll()

    reconcile_mock.assert_awaited_once_with()
    assert worker._next_goal_reconcile_at == 160.0


@pytest.mark.asyncio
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
            "framework.workers.batch_worker.recover_stale_batch_jobs",
            new=AsyncMock(return_value=0),
        ),
        patch(
            "framework.workers.batch_worker.recover_stale_async_jobs",
            new=AsyncMock(return_value=0),
        ),
        patch(
            "framework.workers.batch_worker.reconcile_stale_goal_continuations",
            new=AsyncMock(return_value=GoalContinuationReconciliationResult(scanned=0, closed=0, reassessed=0)),
        ),
        patch(
            "framework.workers.batch_worker.claim_submitted_provider_jobs",
            new=AsyncMock(return_value=submitted_claims),
        ),
        patch.object(
            worker,
            "_poll_provider_job",
            new=AsyncMock(side_effect=[RuntimeError("poll failed"), None]),
        ) as poll_provider_mock,
        patch(
            "framework.workers.batch_worker.get_pending_jobs",
            new=AsyncMock(return_value=[]),
        ) as get_pending_jobs_mock,
    ):
        await worker.poll()

    assert poll_provider_mock.await_count == 2
    get_pending_jobs_mock.assert_awaited_once_with(tenant_id="tenant_a", include_request_payload=False)


@pytest.mark.asyncio
async def test_batch_worker_marks_failed_when_dispatch_raises():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "job_123",
        "request_payload": {"operation": "classify"},
        "metadata": {"operation": "classify"},
    }

    with (
        patch(
            "framework.workers.batch_worker.process_batch_job",
            new=AsyncMock(side_effect=ProviderBatchError("dispatch failed")),
        ),
        patch(
            "framework.workers.batch_worker.fail_queued_job_if_generation",
            new=AsyncMock(return_value=True),
        ) as fail_queued_mock,
    ):
        await worker._process_job(job)

    fail_queued_mock.assert_awaited_once_with(job_id="job_123", claim_generation=0, error="dispatch failed")


@pytest.mark.asyncio
async def test_batch_worker_dispatches_goal_continuation_from_metadata_config():
    worker = BatchJobWorker(tenant="tenant_a")
    request_payload = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "continuation_id": "gcont_1",
        "goal_id": "goal_1",
        "idempotency_key": "wake_1",
    }

    with patch("framework.workers.batch_worker.process_async_job", new=AsyncMock()) as process_async_mock:
        await worker._process_job(
            {
                "id": "job_goal_1",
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


@pytest.mark.asyncio
async def test_batch_worker_logs_when_recovery_mark_failed_raises():
    worker = BatchJobWorker(tenant="tenant_a")
    with (
        patch(
            "framework.workers.batch_worker.fail_queued_job_if_generation",
            new=AsyncMock(side_effect=RuntimeError("write failed")),
        ) as fail_queued_mock,
        patch("framework.workers.batch_worker.logger.error") as logger_error_mock,
        patch("framework.workers.batch_worker._metrics.increment") as metrics_increment_mock,
    ):
        await worker._mark_dispatch_failed("job_123", "dispatch failed")

    fail_queued_mock.assert_awaited_once_with(job_id="job_123", claim_generation=0, error="dispatch failed")
    logger_error_mock.assert_called_once()
    metrics_increment_mock.assert_called_once_with(
        "worker.batch.mark_failed_recovery_failed",
        tags=["tenant:tenant_a", "stage:fail_queued_generation"],
    )


@pytest.mark.asyncio
async def test_batch_worker_does_not_fail_a_newer_queued_generation():
    worker = BatchJobWorker(tenant="tenant_a")
    with (
        patch(
            "framework.workers.batch_worker.fail_queued_job_if_generation",
            new=AsyncMock(return_value=False),
        ) as fail_queued_mock,
        patch("framework.workers.batch_worker.logger.info") as logger_info,
    ):
        await worker._mark_dispatch_failed("job_123", "stale failure", claim_generation=4)

    fail_queued_mock.assert_awaited_once_with(
        job_id="job_123",
        claim_generation=4,
        error="stale failure",
    )
    assert logger_info.call_args.kwargs["event"] == "batch_job_preclaim_failure_stale"


@pytest.mark.asyncio
async def test_batch_worker_marks_registry_unavailable_dispatch_failure():
    worker = BatchJobWorker(tenant="tenant_a")

    async def _registry_unavailable():
        raise AgentRegistryUnavailable("registry offline", operation="get_agent_by_id", agent_id="agent_db_1")

    with (
        patch(
            "framework.workers.batch_worker.fail_queued_job_if_generation",
            new=AsyncMock(return_value=True),
        ) as fail_queued_mock,
        patch("framework.workers.batch_worker.logger.error") as logger_error_mock,
    ):
        await worker._run_background_job("job_async_123", "tool_async", _registry_unavailable)

    fail_queued_mock.assert_awaited_once_with(job_id="job_async_123", claim_generation=0, error="registry offline")
    logger_error_mock.assert_called_once()


@pytest.mark.asyncio
async def test_batch_worker_processes_completion_jobs_without_hard_timeout():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "job_123",
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"operation": "run", "items": [{"content": "hello"}]},
        "metadata": {"operation": "run"},
    }

    with (
        patch(
            "framework.workers.batch_worker.process_batch_job",
            new=AsyncMock(return_value=None),
        ) as process_batch_mock,
        patch(
            "framework.workers.batch_worker.asyncio.wait_for",
            new=AsyncMock(side_effect=AssertionError("regular batch jobs should not be wait_for wrapped")),
        ) as wait_for_mock,
    ):
        await worker._process_job(job)

    process_batch_mock.assert_awaited_once_with(
        job_id="job_123",
        request_payload={"operation": "run", "items": [{"content": "hello"}]},
        tenant_id="tenant_a",
        user_id="auth0|user_123",
    )
    wait_for_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_worker_dispatches_async_jobs_to_async_processor():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "job_async_123",
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"tool_name": "search_web"},
        "metadata": {"operation": "tool_async"},
    }

    with (
        patch(
            "framework.workers.batch_worker.process_async_job",
            new=AsyncMock(return_value=None),
        ) as process_async_mock,
        patch(
            "framework.workers.batch_worker.process_batch_job",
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


@pytest.mark.asyncio
async def test_batch_worker_passes_eval_budget_without_hydrating_work_items(monkeypatch):
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "evaluation_job_123",
        "created_by_user_id": "auth0|user_123",
        "metadata": {
            "operation": "evaluation_run",
            "config": {"run_id": "eval_123", "principal": {"user_id": "auth0|user_123"}},
            "budget_context": {"provider": "syncly"},
        },
    }
    dispatched: dict[str, object] = {}
    process_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(evals, "process_evaluation_run_job", process_mock)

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
        budget_context={"provider": "syncly"},
        tenant_id="tenant_a",
        user_id="auth0|user_123",
    )


@pytest.mark.asyncio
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
            "budget_context": {"provider": "syncly"},
        },
    }
    process_mock = AsyncMock(side_effect=ValueError("invalid persisted payload"))
    fail_run_mock = AsyncMock(return_value=generation_is_current)
    monkeypatch.setattr(evals, "process_evaluation_run_job", process_mock)
    monkeypatch.setattr(evals.EvaluationRunService, "fail_run", fail_run_mock)

    with patch(
        "framework.workers.batch_worker.fail_queued_job_if_generation",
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


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["kb_ingest", "kb_refresh", "kb_reindex"])
async def test_kb_jobs_inherit_saved_funding_without_leaking_into_worker(monkeypatch, operation):
    from framework.batch import processor

    worker = BatchJobWorker(tenant="tenant_a")
    funding = tenant_budget_context("tenant_a")
    ambient = tenant_budget_context("unrelated_tenant")
    observed = []

    async def ingest(**kwargs):
        observed.append((get_current_budget_context(), get_auth_principal().tenant_name, kwargs))

    if operation == "kb_ingest":
        monkeypatch.setattr(processor, "process_kb_ingest_job", ingest)
    else:
        monkeypatch.setattr("framework.workers.batch_worker.process_kb_index_job", ingest)
    job = {
        "id": f"{operation}_funded",
        "metadata": {
            "operation": operation,
            "config": {"kb_id": "00000000-0000-0000-0000-000000000001"},
            "budget_context": funding.model_dump(mode="json", by_alias=True),
        },
    }
    with budget_context_scope(ambient):
        await worker._process_job(job)
        assert get_current_budget_context() == ambient
        await worker._async_job_tasks[job["id"]]
        assert get_current_budget_context() == ambient

    assert observed == [
        (
            funding,
            "tenant_a",
            {
                "job_id": job["id"],
                "request_payload": job["metadata"]["config"],
                "tenant_id": "tenant_a",
                **({"operation": operation} if operation != "kb_ingest" else {}),
            },
        )
    ]
    worker._reap_finished_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize("budget_context", [None, {"provider": "untrusted"}])
async def test_kb_ingest_rejects_missing_or_invalid_funding_before_dispatch(monkeypatch, budget_context):
    from framework.batch import processor

    worker = BatchJobWorker(tenant="tenant_a")
    ingest = AsyncMock()
    monkeypatch.setattr(processor, "process_kb_ingest_job", ingest)
    fail_job = AsyncMock(return_value=True)
    monkeypatch.setattr("framework.workers.batch_worker.fail_queued_job_if_generation", fail_job)
    job = {
        "id": "kb_ingest_unfunded",
        "metadata": {"operation": "kb_ingest", "config": {"kb_id": "kb_a"}, "budget_context": budget_context},
    }

    await worker._process_job(job)

    ingest.assert_not_awaited()
    assert not worker._async_job_tasks
    fail_job.assert_awaited_once()
    assert fail_job.await_args.kwargs["job_id"] == job["id"]
    assert fail_job.await_args.kwargs["error"] == "KB indexing job has no valid trusted budget context"


@pytest.mark.asyncio
async def test_batch_worker_dispatches_goal_continuation_jobs_to_async_processor():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "goal_continuation_job_123",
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
            "framework.workers.batch_worker.process_async_job",
            new=AsyncMock(return_value=None),
        ) as process_async_mock,
        patch(
            "framework.workers.batch_worker.process_batch_job",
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


@pytest.mark.asyncio
async def test_batch_worker_dispatches_goal_progress_jobs_to_async_processor():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "goal_progress_job_123",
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
            "framework.workers.batch_worker.process_async_job",
            new=AsyncMock(return_value=None),
        ) as process_async_mock,
        patch(
            "framework.workers.batch_worker.process_batch_job",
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


@pytest.mark.asyncio
async def test_batch_worker_dispatches_goal_timers_to_async_processor():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "goal_timer_job_123",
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
            "framework.workers.batch_worker.process_async_job",
            new=AsyncMock(return_value=None),
        ) as process_async_mock,
        patch(
            "framework.workers.batch_worker.process_batch_job",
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


@pytest.mark.asyncio
async def test_batch_worker_dispatches_artifact_goal_jobs_to_artifact_goal_processor():
    worker = BatchJobWorker(tenant="tenant_a")
    job = {
        "id": "artifact_goal_job_123",
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"conversation_id": "conv_1"},
        "metadata": {"operation": ARTIFACT_ACTION_FOLLOW_UP_OPERATION},
    }

    with (
        patch(
            "framework.workers.batch_worker.process_artifact_goal_follow_up_job",
            new=AsyncMock(return_value=None),
        ) as process_artifact_goal_mock,
        patch(
            "framework.workers.batch_worker.process_batch_job",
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


@pytest.mark.asyncio
async def test_batch_worker_marks_async_dispatch_failure_terminal():
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    job = {
        "id": "job_async_123",
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"tool_name": "search_web"},
        "metadata": {"operation": "tool_async"},
    }

    with (
        patch(
            "framework.workers.batch_worker.process_async_job",
            new=AsyncMock(
                side_effect=AgentRegistryUnavailable(
                    "agent lookup failed",
                    operation="get_agent_by_id",
                    agent_id="agent_db_1",
                )
            ),
        ),
        patch(
            "framework.workers.batch_worker.fail_queued_job_if_generation",
            new=AsyncMock(return_value=True),
        ) as fail_queued,
    ):
        await worker._process_job(job)
        await worker._async_job_tasks["job_async_123"]

    fail_queued.assert_awaited_once_with(job_id="job_async_123", claim_generation=0, error="agent lookup failed")
    assert capacity.active_count == 0


@pytest.mark.asyncio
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
            "framework.workers.batch_worker.process_async_job",
            new=AsyncMock(side_effect=RuntimeError("budget admission failed")),
        ),
        patch(
            "framework.workers.batch_worker.fail_queued_job_if_generation",
            new=AsyncMock(return_value=True),
        ) as fail_queued,
        patch("framework.workers.batch_worker.logger.error") as logger_error,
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


@pytest.mark.asyncio
async def test_batch_worker_defers_async_job_when_process_capacity_is_full():
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    existing_lease = capacity.try_acquire(tenant="tenant_b", operation="tool_async")
    assert existing_lease is not None
    job = {
        "id": "job_async_123",
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"tool_name": "search_web"},
        "metadata": {"operation": "tool_async"},
    }

    with patch(
        "framework.workers.batch_worker.process_async_job",
        new=AsyncMock(return_value=None),
    ) as process_async_mock:
        await worker._process_job(job)

    process_async_mock.assert_not_awaited()
    assert capacity.waiting_tenants() == ("tenant_a",)
    existing_lease.release()


@pytest.mark.asyncio
async def test_batch_worker_shutdown_cancels_background_tasks():
    capacity = BatchJobBackgroundCapacity(1)
    worker = BatchJobWorker(tenant="tenant_a", background_capacity=capacity)
    started = asyncio.Event()

    async def _never_finishes(**_kwargs):
        started.set()
        await asyncio.Event().wait()

    job = {
        "id": "job_async_123",
        "created_by_user_id": "auth0|user_123",
        "request_payload": {"tool_name": "search_web"},
        "metadata": {"operation": "tool_async"},
    }
    with patch("framework.workers.batch_worker.process_async_job", new=_never_finishes):
        await worker._process_job(job)
        await started.wait()
        task = worker._async_job_tasks["job_async_123"]

        await worker.shutdown_background_tasks(timeout_seconds=1)

    assert task.cancelled()
    assert worker._async_job_tasks == {}
    assert capacity.active_count == 0


@pytest.mark.asyncio
async def test_single_batch_worker_starts_app_runtime_before_evaluation_job(monkeypatch):
    worker = SingleBatchJobWorker(tenant="tenant_a", job_id="job_123")
    registry = object()
    job = {
        "id": "job_123",
        "created_by_user_id": "auth0|user_123",
        "claim_generation": 0,
        "metadata": {"operation": "evaluation_run", "config": {"run_id": "eval_123"}},
    }
    finished = asyncio.Event()

    async def process_evaluation_job(**_kwargs):
        assert get_agent_registry() is registry
        assert get_current_tenant() == "tenant_a"
        finished.set()

    @asynccontextmanager
    async def app_lifespan(_app):
        set_agent_registry(registry)
        try:
            yield
        finally:
            set_agent_registry(None)

    monkeypatch.setattr(evals, "process_evaluation_run_job", process_evaluation_job)
    monkeypatch.setattr(app.router, "lifespan_context", app_lifespan)

    with (
        patch("framework.batch.job_store.get_status", new=AsyncMock(return_value=job)) as get_status_mock,
        patch(
            "framework.workers.batch_worker.get_batch_job_background_capacity",
            return_value=BatchJobBackgroundCapacity(1),
        ),
    ):
        await _run_single_batch_job(worker)

    get_status_mock.assert_awaited_once_with("job_123")
    assert finished.is_set()
