"""Per-tenant batch job worker.

``app.lifespan`` keeps one ``BatchJobWorker`` per initialised tenant and calls ``poll()`` inside that tenant's
``tenant_context`` on every tick. Long-lived operations run as background tasks admitted by the process-wide
``BatchJobBackgroundCapacity``; regular batch completions and provider batch submissions are awaited inline.
"""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from agentflow_core.agent_registry_errors import AgentRegistryUnavailable
from agentflow_core.agents.foreground_continuations import foreground_continuation_processor
from agentflow_core.agents.question_answer_follow_up import QUESTION_ANSWER_FOLLOW_UP_OPERATION
from agentflow_core.artifacts.follow_up import (
    ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
    GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION,
)
from agentflow_core.attachments.slide_deck_jobs import process_slide_deck_job
from agentflow_core.batch import system_kb_reindex_job
from agentflow_core.batch.async_job_recovery import recover_stale_async_jobs
from agentflow_core.batch.job_store import (
    ASYNC_JOB_OPERATIONS,
    SubmittedProviderJobClaim,
    claim_submitted_provider_jobs,
    defer_queued_job_if_generation,
    expire_stopped_dispatch_claim,
    fail_queued_job_if_generation,
    get_pending_jobs,
    recover_stale_batch_jobs,
)
from agentflow_core.batch.kb_object_purge import process_kb_object_purge_job
from agentflow_core.batch.kb_purge import process_kb_purge_job
from agentflow_core.batch.legacy_extraction_backfill import process_legacy_extraction_job
from agentflow_core.batch.processor import (
    poll_submitted_provider_batch_job,
    process_batch_job,
    process_kb_index_job,
    process_kb_ingest_job,
    process_provider_batch_submission,
)
from agentflow_core.batch.provider_batches import ProviderBatchError, is_provider_batch_request
from agentflow_core.config.settings import settings, settings as process_settings
from agentflow_core.database.errors import DatabaseBusyError
from agentflow_core.decisions.jobs import process_decision_job
from agentflow_core.evals.run_job import evaluation_run_job_processor
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.integrations.action_completion import INTEGRATION_CONNECTED_FOLLOW_UP_OPERATION
from agentflow_core.memory.reembed_job import process_memory_reembed_job
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import MetricsClient
from agentflow_core.security.redaction import exception_log_data, redact_text
from agentflow_core.slack.jobs import process_slack_turn_job
from agentflow_core.teams.jobs import process_teams_turn_job
from agentflow_core.tools import approval_manager
from agentflow_core.tools.foreground_approvals import (
    foreground_approval_processor,
    reconcile_foreground_approval_lifecycle,
)
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.workers import (  # noqa: F401 - register outbox handlers
    agent_lab_recommendation_jobs,
    outbox_handlers,
)
from agentflow_core.workers.agent_jobs import process_artifact_goal_follow_up_job, process_async_job
from agentflow_core.workers.agent_lab_dispatch_jobs import lab_lane_job_processor
from agentflow_core.workers.batch_capacity import (
    BatchJobBackgroundCapacity,
    get_batch_job_background_capacity,
    job_capacity_context,
)
from agentflow_core.workers.goal_wait_setup import process_goal_wait_setup_job

logger = get_logger()
_metrics = MetricsClient.get()
_COMPLETION_OPERATION = "completion"
_DISPATCH_FAILURE_ERRORS = (AgentRegistryUnavailable, ConnectionError, ProviderBatchError, TimeoutError)
_ROOT_FOLLOW_UP_OPERATIONS = frozenset(
    {
        ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
        GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION,
        QUESTION_ANSWER_FOLLOW_UP_OPERATION,
        INTEGRATION_CONNECTED_FOLLOW_UP_OPERATION,
    }
)
_KB_INDEX_OPERATIONS = frozenset({"kb_refresh", "kb_reindex"})
# Specialized background processors; remaining completion jobs use the same process-wide capacity.
_BACKGROUND_OPERATIONS = (
    frozenset(
        {
            "kb_ingest",
            "kb_purge",
            "kb_object_purge",
            "kb_legacy_extraction",
            "system_kb_reindex",
            "memory_reembed",
            "slide_deck_prepare",
            "agent_lab_recommendation",
            "agent_lab_lane",
            "foreground_approval",
            "foreground_continuation",
            "goal_wait_setup",
            "evaluation_run",
            "decision",
            "slack_turn",
            "teams_turn",
        }
    )
    | _KB_INDEX_OPERATIONS
    | ASYNC_JOB_OPERATIONS
    | _ROOT_FOLLOW_UP_OPERATIONS
)
# Job metadata owns these request-payload keys: the payload copy must match it or be absent.
_METADATA_OWNED_PAYLOAD_KEYS = ("model_policy_overlay", "runtime_scope_snapshot", "budget_context")
# Their processors receive ``budget_context`` from job metadata as an argument, never through the payload.
_PAYLOAD_EXCLUDES_BUDGET_CONTEXT_OPERATIONS = frozenset(
    {
        "evaluation_run",
        "agent_lab_recommendation",
        "kb_ingest",
        "kb_refresh",
        "kb_reindex",
        "kb_purge",
        "kb_object_purge",
        "kb_legacy_extraction",
    }
)


def batch_worker_poll_interval_seconds() -> float:
    return process_settings.BATCH_WORKER_POLL_INTERVAL_SECONDS


def _request_payload_from_job(job: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Build a processor's request payload from the job row, projecting the metadata-owned keys onto it.

    The payload is the job's ``request_payload`` when the row carries one, else its ``metadata["config"]``.
    Each metadata-owned key is copied from metadata (rejecting a conflicting payload copy) or removed when
    metadata does not carry it, so a payload can never smuggle in its own policy, scope or budget.
    """
    request_payload = job.get("request_payload")
    if isinstance(request_payload, dict):
        payload = dict(request_payload)
    else:
        config = metadata.get("config")
        payload = dict(config) if isinstance(config, dict) else {}
    operation = metadata.get("operation")
    for key in _METADATA_OWNED_PAYLOAD_KEYS:
        owned_by_metadata = key in metadata and not (
            key == "budget_context" and operation in _PAYLOAD_EXCLUDES_BUDGET_CONTEXT_OPERATIONS
        )
        if not owned_by_metadata:
            payload.pop(key, None)
            continue
        if key in payload and payload[key] != metadata[key]:
            raise ValueError(f"Job config {key} conflicts with job metadata")
        payload[key] = metadata[key]
    return payload


class BatchJobWorker:
    """Processes one tenant's queued batch jobs.

    Long-lived operations (``_BACKGROUND_OPERATIONS``) are dispatched as asyncio tasks so they can run for
    minutes without blocking the poll; each holds a slot of the shared ``BatchJobBackgroundCapacity`` until it
    finishes. Batch completions and provider submissions use the same capacity-managed dispatch.
    """

    def __init__(self, tenant: str, *, background_capacity: BatchJobBackgroundCapacity | None = None) -> None:
        self.tenant = tenant
        self._prefer_interactive = True
        self._async_job_tasks: dict[str, asyncio.Task] = {}
        self._background_capacity = background_capacity or get_batch_job_background_capacity()
        self._capacity_deferred_during_poll = False

    def _reap_finished_tasks(self) -> None:
        finished = [job_id for job_id, task in self._async_job_tasks.items() if task.done()]
        for job_id in finished:
            task = self._async_job_tasks.pop(job_id)
            exception = None if task.cancelled() else task.exception()
            if exception is not None:
                logger.error(
                    "Async job task failed with unhandled exception",
                    event="batch_job_task_unhandled",
                    data={"job_id": job_id, "tenant": self.tenant, "error_type": type(exception).__name__},
                    exc_info=(type(exception), exception, exception.__traceback__),
                )

    async def _mark_dispatch_failed(
        self,
        job_id: str,
        error: str,
        claim_generation: int,
        on_preclaim_failure: Callable[[str], Awaitable[bool]] | None,
    ) -> None:
        try:
            if on_preclaim_failure is None:
                failed = await fail_queued_job_if_generation(
                    job_id=job_id,
                    claim_generation=claim_generation,
                    error=error,
                )
            else:
                failed = await on_preclaim_failure(error)
        except Exception as exc:  # noqa: BLE001 - terminal recovery must be best-effort and observable.
            logger.error(
                "Failed to terminalize queued batch job after dispatch failure",
                event="batch_job_preclaim_terminalize_failed",
                exc_info=True,
                data={
                    "job_id": job_id,
                    "claim_generation": claim_generation,
                    "tenant": self.tenant,
                    "error_type": type(exc).__name__,
                },
            )
            _metrics.increment(
                "worker.batch.mark_failed_recovery_failed",
                tags=[f"tenant:{self.tenant}", "stage:fail_queued_generation"],
            )
            return
        if not failed:
            logger.info(
                "Skipped stale batch dispatch failure after job state advanced",
                event="batch_job_preclaim_failure_stale",
                data={
                    "job_id": job_id,
                    "claim_generation": claim_generation,
                    "tenant": self.tenant,
                },
            )

    async def _run_background_job(
        self,
        job_id: str,
        operation: str,
        awaitable_factory: Callable[[], Awaitable[Any]],
        claim_generation: int,
        on_preclaim_failure: Callable[[str], Awaitable[bool]] | None,
    ) -> None:
        """Run one background job and terminalize it if it raises.

        A processor normally owns terminal state after ``mark_processing``. If it raises before claiming, the
        row is still queued and the next poll would dispatch it forever, so the failure is recorded here. That is
        safe after a claim too, because the transition is fenced to the exact queued claim generation this worker
        observed. Expected operational failures (``_DISPATCH_FAILURE_ERRORS``) and programming or validation
        defects are logged under separate events.
        """
        try:
            await awaitable_factory()
        except asyncio.CancelledError:
            # The awaited processor has finished unwinding its producer and heartbeat.
            # Its next claim is exactly one generation beyond the queued dispatch snapshot.
            try:
                await expire_stopped_dispatch_claim(job_id=job_id, claim_generation=claim_generation + 1)
            except Exception as exc:  # noqa: BLE001 - retain crash recovery if shutdown storage is unavailable.
                logger.warning(
                    "Could not expire stopped background job claim during shutdown",
                    event="batch_job_shutdown_claim_expiry_failed",
                    data={"job_id": job_id, "tenant": self.tenant, "error_type": type(exc).__name__},
                    exc_info=True,
                )
            raise
        except DatabaseBusyError as exc:
            delay_seconds = max(1, min(60, exc.retry_after_seconds))
            logger.info(
                "Deferred batch dispatch while database capacity is unavailable",
                event="batch_job_preclaim_capacity_deferred",
                data={"job_id": job_id, "tenant": self.tenant, "retry_after_seconds": delay_seconds},
            )
            try:
                await defer_queued_job_if_generation(
                    job_id=job_id, claim_generation=claim_generation, delay_seconds=delay_seconds
                )
            except DatabaseBusyError:
                # Admission can also refuse the deferral write. Keep the queued row intact
                # and retain this supervised task through a cancellable cooldown.
                await asyncio.sleep(delay_seconds)
        except Exception as exc:
            expected = isinstance(exc, _DISPATCH_FAILURE_ERRORS)
            logger.error(
                "Background batch job failed before processor handled it"
                if expected
                else "Background batch job raised before processor handled it",
                event="batch_job_preclaim_failed" if expected else "batch_job_preclaim_unhandled",
                data={
                    "job_id": job_id,
                    "operation": operation,
                    "tenant": self.tenant,
                    "error_type": type(exc).__name__,
                },
                exc_info=True,
            )
            await self._mark_dispatch_failed(job_id, str(exc), claim_generation, on_preclaim_failure)

    def _dispatch_background_job(
        self,
        *,
        job_id: str,
        operation: str,
        awaitable_factory: Callable[[], Awaitable[Any]],
        claim_generation: int,
        on_preclaim_failure: Callable[[str], Awaitable[bool]] | None = None,
    ) -> bool:
        existing_task = self._async_job_tasks.get(job_id)
        if existing_task is not None and not existing_task.done():
            return False

        lease = self._background_capacity.try_acquire(tenant=self.tenant, operation=operation)
        if lease is None:
            self._capacity_deferred_during_poll = True
            return False

        runner: Coroutine[Any, Any, None] | None = None
        try:
            runner = self._run_background_job(
                job_id,
                operation,
                awaitable_factory,
                claim_generation,
                on_preclaim_failure,
            )
            task = asyncio.create_task(
                runner, name=f"{operation}_{job_id}", context=job_capacity_context(job_id, lease)
            )
            task.add_done_callback(lambda _task, capacity_lease=lease: capacity_lease.release())
        except BaseException:
            if runner is not None:
                runner.close()
            lease.release()
            raise
        self._async_job_tasks[job_id] = task
        return True

    async def shutdown_background_tasks(self, timeout_seconds: float = 5.0, *, drain_seconds: float = 0.0) -> None:
        """Allow a process drain before cancellation. Removed tenants stop immediately."""
        self._background_capacity.finish_tenant_poll(tenant=self.tenant, keep_waiting=False)
        self._reap_finished_tasks()
        active_tasks = [task for task in self._async_job_tasks.values() if not task.done()]
        if not active_tasks:
            return
        # A completed model turn may still be sending its reply. Keep leases alive until delivery finishes.
        try:
            if drain_seconds:
                await asyncio.wait(active_tasks, timeout=drain_seconds)
        finally:
            for task in active_tasks:
                if not task.done():
                    task.cancel()
        _done, pending = await asyncio.wait(active_tasks, timeout=timeout_seconds)
        if pending:
            logger.warning(
                "Timed out waiting for background batch tasks to stop",
                event="batch_worker_shutdown_timeout",
                data={
                    "tenant": self.tenant,
                    "active_tasks": sum(1 for task in active_tasks if not task.done()),
                    "timeout_seconds": timeout_seconds,
                },
            )
        self._reap_finished_tasks()

    async def poll(self) -> None:
        """Recover stale jobs, poll submitted provider batches, process pending jobs, and reconcile goals."""
        tags = [f"tenant:{self.tenant}"]
        _metrics.increment("worker.batch.poll", tags=tags)
        self._capacity_deferred_during_poll = False
        try:
            self._reap_finished_tasks()

            recovered_batch_jobs = await recover_stale_batch_jobs()
            recovered_jobs = await recover_stale_async_jobs(tenant_id=self.tenant)
            if recovered_batch_jobs or recovered_jobs:
                _metrics.increment(
                    "worker.batch.stale_jobs_recovered",
                    value=recovered_batch_jobs + recovered_jobs,
                    tags=tags,
                )
            if recovered_jobs:
                logger.warning(
                    "Recovered stale async batch jobs",
                    event="batch_async_jobs_recovered",
                    data={"tenant": self.tenant, "recovered_jobs": recovered_jobs},
                )

            if (
                settings.AGENTFLOW_DURABLE_BACKGROUND_APPROVALS_ENABLED
                or settings.AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED
            ):
                await approval_manager.queue_resolved_dispatch_waits()

            if settings.AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED:
                await reconcile_foreground_approval_lifecycle()

            submitted_claims = await claim_submitted_provider_jobs()
            for claim in submitted_claims:
                try:
                    await self._poll_provider_job(claim)
                except Exception as exc:  # noqa: BLE001 - one provider job must not stop the others.
                    logger.error(
                        "Submitted provider batch job failed in worker polling",
                        event="batch_provider_job_poll_failed",
                        exc_info=True,
                        data={"job_id": claim.ownership.job_id, "tenant": self.tenant, **exception_log_data(exc)},
                    )
                    _metrics.increment(
                        "worker.batch.provider_jobs_poll_failed",
                        tags=[f"tenant:{self.tenant}", "reason:error"],
                    )

            pending_jobs = await get_pending_jobs(
                include_request_payload=False, prefer_interactive=self._prefer_interactive
            )
            if pending_jobs:
                oldest_created_at = min(job["created_at"] for job in pending_jobs)
                _metrics.histogram(
                    "worker.batch.oldest_queue_age_ms",
                    max(0.0, (utc_now_aware() - oldest_created_at).total_seconds() * 1000.0),
                    tags=tags,
                )
                logger.info(f"Found {len(pending_jobs)} pending batch job(s) for tenant '{self.tenant}'")
                tasks_before = len(self._async_job_tasks)
                for job in pending_jobs:
                    await self._process_job(job)
                if len(self._async_job_tasks) > tasks_before:
                    # Grant the oldest job first admission on alternate successful dispatch polls.
                    self._prefer_interactive = not self._prefer_interactive

        finally:
            self._background_capacity.finish_tenant_poll(
                tenant=self.tenant,
                keep_waiting=self._capacity_deferred_during_poll,
            )

    def _evaluation_run_preclaim_failure(
        self, job_id: str, metadata: dict[str, Any], claim_generation: int
    ) -> Callable[[str], Awaitable[bool]]:
        """Return the terminalizer that fails the job's evaluation run (``config.run_id``, required at enqueue)."""
        run_id = metadata["config"]["run_id"]
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("An evaluation_run job requires config.run_id")

        async def fail_evaluation_run(error: str) -> bool:

            return await EvaluationRunService.fail_run(
                run_id=run_id,
                job_id=job_id,
                error=redact_text(error, max_chars=500),
                failed_claim_generation=claim_generation,
            )

        return fail_evaluation_run

    def _background_job_factory(
        self,
        job: dict[str, Any],
        operation: str,
        metadata: dict[str, Any],
        request_payload: dict[str, Any],
    ) -> Callable[[], Awaitable[Any]]:
        """Return the processor call for a background operation."""
        job_id: str = job["id"]
        user_id: str | None = job["created_by_user_id"]
        if operation == "kb_legacy_extraction":
            return lambda: process_legacy_extraction_job(
                job_id=job_id, request_payload=request_payload, tenant_id=self.tenant
            )
        if operation == "kb_object_purge":
            return lambda: process_kb_object_purge_job(
                job_id=job_id, request_payload=request_payload, tenant_id=self.tenant
            )
        if operation == "kb_purge":
            return lambda: process_kb_purge_job(job_id=job_id, request_payload=request_payload, tenant_id=self.tenant)
        if operation == "kb_ingest":
            return lambda: process_kb_ingest_job(job_id=job_id, request_payload=request_payload, tenant_id=self.tenant)
        if operation in _KB_INDEX_OPERATIONS:
            return lambda: process_kb_index_job(
                job_id=job_id,
                request_payload=request_payload,
                tenant_id=self.tenant,
                operation=operation,
            )
        if operation == "system_kb_reindex":
            return lambda: system_kb_reindex_job.process_system_kb_reindex_job(
                job_id=job_id, request_payload=request_payload, tenant_id=self.tenant
            )
        if operation == "memory_reembed":
            return lambda: process_memory_reembed_job(job_id=job_id, tenant_id=self.tenant)
        if operation == "slide_deck_prepare":
            return lambda: process_slide_deck_job(job_id=job_id, request_payload=request_payload, tenant_id=self.tenant)
        if operation == "agent_lab_lane":
            process_agent_lab_lane_job = lab_lane_job_processor()

            return lambda: process_agent_lab_lane_job(
                job_id=job_id, request_payload=request_payload, tenant_id=self.tenant, user_id=user_id
            )
        if operation == "goal_wait_setup":
            return lambda: process_goal_wait_setup_job(
                job_id=job_id, request_payload=request_payload, tenant_id=self.tenant, user_id=user_id
            )
        if operation == "foreground_approval":
            processor = foreground_approval_processor()
            return lambda: processor(
                job_id=job_id, request_payload=request_payload, tenant_id=self.tenant, user_id=user_id
            )
        if operation == "foreground_continuation":
            processor = foreground_continuation_processor()
            return lambda: processor(
                job_id=job_id, request_payload=request_payload, tenant_id=self.tenant, user_id=user_id
            )
        if operation == "agent_lab_recommendation":
            return lambda: agent_lab_recommendation_jobs.process_agent_lab_recommendation_job(
                job_id=job_id,
                request_payload=request_payload,
                tenant_id=self.tenant,
                budget_context=metadata.get("budget_context"),
            )
        if operation == "evaluation_run":
            process_evaluation_run_job = evaluation_run_job_processor()
            return lambda: process_evaluation_run_job(
                job_id=job_id,
                request_payload=request_payload,
                budget_context=metadata.get("budget_context"),
                tenant_id=self.tenant,
                user_id=user_id,
            )
        if operation == "decision":
            return lambda: process_decision_job(job_id, request_payload, self.tenant, user_id)
        if operation == "teams_turn":
            teams_payload = dict(request_payload)
            teams_payload.pop("runtime_scope_snapshot", None)
            return lambda: process_teams_turn_job(job_id=job_id, tenant_id=self.tenant, request_payload=teams_payload)
        if operation == "slack_turn":
            slack_request_payload = dict(request_payload)
            slack_request_payload.pop("runtime_scope_snapshot", None)
            return lambda: process_slack_turn_job(
                job_id=job_id, tenant_id=self.tenant, request_payload=slack_request_payload
            )
        operation_request_payload = {**request_payload, "operation": operation}
        if operation in ASYNC_JOB_OPERATIONS:
            return lambda: process_async_job(
                job_id=job_id,
                request_payload=operation_request_payload,
                tenant_id=self.tenant,
                user_id=user_id,
            )
        return lambda: process_artifact_goal_follow_up_job(
            job_id=job_id,
            request_payload=operation_request_payload,
            tenant_id=self.tenant,
            user_id=user_id,
        )

    async def _process_job(self, job: dict[str, Any]) -> None:
        """Dispatch one queued job under process-wide background capacity.

        Any exception while preparing the job for dispatch terminalizes that job at its observed claim generation,
        so one malformed job cannot hold its place among the oldest queued jobs and stall the tenant's queue.
        Expected operational failures (``_DISPATCH_FAILURE_ERRORS``) during dispatch terminalize the job the same
        way; any other dispatch exception propagates to the caller of ``poll()``.
        """
        job_id: str = job["id"]
        claim_generation = job["claim_generation"]
        metadata: dict[str, Any] = job["metadata"]
        operation = metadata.get("operation")
        on_preclaim_failure: Callable[[str], Awaitable[bool]] | None = None
        awaitable_factory: Callable[[], Awaitable[Any]] | None = None
        try:
            if type(claim_generation) is not int or claim_generation < 0:
                raise ValueError("Batch job claim_generation must be a non-negative integer")
            if operation == "evaluation_run":
                on_preclaim_failure = self._evaluation_run_preclaim_failure(job_id, metadata, claim_generation)
            request_payload = _request_payload_from_job(job, metadata)
            if operation in _BACKGROUND_OPERATIONS:
                awaitable_factory = self._background_job_factory(job, operation, metadata, request_payload)
            else:

                async def run_completion() -> None:
                    provider_batch = is_provider_batch_request(request_payload)
                    processor = process_provider_batch_submission if provider_batch else process_batch_job
                    await processor(
                        job_id=job_id,
                        request_payload=request_payload,
                        tenant_id=self.tenant,
                        user_id=job["created_by_user_id"],
                    )
                    metric = "provider_jobs_submitted" if provider_batch else "jobs_processed"
                    _metrics.increment(f"worker.batch.{metric}", tags=[f"tenant:{self.tenant}"])

                awaitable_factory = run_completion
        except Exception as exc:
            logger.error(
                "Batch job failed before dispatch",
                event="batch_job_predispatch_failed",
                exc_info=True,
                data={"job_id": job_id, "operation": operation, "tenant": self.tenant, **exception_log_data(exc)},
            )
            _metrics.increment("worker.batch.jobs_failed", tags=[f"tenant:{self.tenant}", "reason:predispatch"])
            await self._mark_dispatch_failed(job_id, str(exc), claim_generation, on_preclaim_failure)
            return
        try:
            assert awaitable_factory is not None
            dispatched = self._dispatch_background_job(
                job_id=job_id,
                # Completion batches (POST /batches, /batches/upload) may carry no operation in their metadata.
                operation=operation or _COMPLETION_OPERATION,
                awaitable_factory=awaitable_factory,
                claim_generation=claim_generation,
                on_preclaim_failure=on_preclaim_failure,
            )
            if dispatched:
                logger.info(
                    "Dispatched batch job as background task",
                    event="batch_job_background_dispatched",
                    data={"job_id": job_id, "operation": operation, "tenant": self.tenant},
                )
        except _DISPATCH_FAILURE_ERRORS as exc:
            logger.error(
                "Batch job failed in worker dispatch",
                event="batch_job_dispatch_failed",
                exc_info=True,
                data={"job_id": job_id, "operation": operation, "tenant": self.tenant, **exception_log_data(exc)},
            )
            _metrics.increment("worker.batch.jobs_failed", tags=[f"tenant:{self.tenant}", "reason:error"])
            await self._mark_dispatch_failed(job_id, str(exc), claim_generation, on_preclaim_failure)

    async def _poll_provider_job(self, claim: SubmittedProviderJobClaim) -> None:
        job = claim.job
        metadata: dict[str, Any] = job["metadata"]
        await poll_submitted_provider_batch_job(
            ownership=claim.ownership,
            request_payload=_request_payload_from_job(job, metadata),
            metadata=metadata,
            tenant_id=self.tenant,
            owner_user_id=job["created_by_user_id"],
            job_created_at=job["created_at"],
        )
