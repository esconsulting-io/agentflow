"""
Batch Job Worker for AgentFlow.

Processes batch jobs for a specific tenant

Can be run as:
    TENANT=acme-corp uv run python -m framework.workers.batch_worker

Or deployed as an ECS task with TENANT environment override.
"""

import argparse
import asyncio
from collections.abc import Awaitable, Callable, Coroutine
import json
import math
import os
import time
from typing import Any

from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.artifacts.follow_up import (
    ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
    GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION,
)
from framework.batch.job_store import (
    ASYNC_JOB_OPERATIONS,
    SubmittedProviderJobClaim,
    claim_submitted_provider_jobs,
    fail_queued_job_if_generation,
    get_pending_jobs,
    recover_stale_async_jobs,
    recover_stale_batch_jobs,
)
from framework.batch.processor import (
    poll_submitted_provider_batch_job,
    process_artifact_goal_follow_up_job,
    process_async_job,
    process_batch_job,
    process_kb_index_job,
    process_provider_batch_submission,
)
from framework.batch.provider_batches import ProviderBatchError, is_provider_batch_request
from framework.context.tool_context import build_internal_proxy_principal, current_auth_principal
from framework.execution.runtime_scope_snapshot import require_runtime_scope_snapshot
from framework.llm.model_registry import is_initial_catalog_refresh_complete, is_model_catalog_ready
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import MetricsClient
from framework.security.redaction import redact_text
from framework.services.goal_continuation_reconciliation import reconcile_stale_goal_continuations
from framework.services.question_answer_follow_up import QUESTION_ANSWER_FOLLOW_UP_OPERATION
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.validation import require_non_empty_str
from framework.workers.base import PollingWorker, TenantWorker
from framework.workers.batch_capacity import (
    BatchJobBackgroundCapacity,
    get_batch_job_background_capacity,
    job_capacity_context,
)

logger = get_logger()
_metrics = MetricsClient.get()
DEFAULT_BATCH_WORKER_POLL_INTERVAL_SECONDS = 2.0
DEFAULT_GOAL_RECONCILE_INTERVAL_SECONDS = 60.0
CLI_DEFAULT_BATCH_WORKER_POLL_INTERVAL_SECONDS = 10.0
_DISPATCH_FAILURE_ERRORS = (AgentRegistryUnavailable, ConnectionError, ProviderBatchError, TimeoutError)
_ROOT_FOLLOW_UP_OPERATIONS = frozenset(
    {
        ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
        GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION,
        QUESTION_ANSWER_FOLLOW_UP_OPERATION,
    }
)


def _positive_float_env(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        parsed = float(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a finite number greater than or equal to 0.1") from exc
    if not math.isfinite(parsed) or parsed < 0.1:
        raise ValueError(f"{name} must be a finite number greater than or equal to 0.1")
    return parsed


def batch_worker_poll_interval_seconds() -> float:
    return _positive_float_env("BATCH_WORKER_POLL_INTERVAL_SECONDS", DEFAULT_BATCH_WORKER_POLL_INTERVAL_SECONDS)


def _request_payload_from_job(job: dict[str, Any], metadata: dict[str, Any] | None) -> dict[str, Any]:
    request_payload = job.get("request_payload")
    if isinstance(request_payload, dict):
        payload = dict(request_payload)
    else:
        config = metadata.get("config") if isinstance(metadata, dict) else None
        payload = dict(config) if isinstance(config, dict) else {}
    if isinstance(metadata, dict) and "model_policy_overlay" in metadata:
        if "model_policy_overlay" in payload and payload["model_policy_overlay"] != metadata["model_policy_overlay"]:
            raise ValueError("Job config model_policy_overlay conflicts with job metadata")
        payload["model_policy_overlay"] = metadata["model_policy_overlay"]
    else:
        payload.pop("model_policy_overlay", None)
    if isinstance(metadata, dict) and "runtime_scope_snapshot" in metadata:
        if (
            "runtime_scope_snapshot" in payload
            and payload["runtime_scope_snapshot"] != metadata["runtime_scope_snapshot"]
        ):
            raise ValueError("Job config runtime_scope_snapshot conflicts with job metadata")
        payload["runtime_scope_snapshot"] = metadata["runtime_scope_snapshot"]
    else:
        payload.pop("runtime_scope_snapshot", None)
    operation = metadata.get("operation") if isinstance(metadata, dict) else None
    budget_context_operations = {"evaluation_run", "agent_lab_recommendation", "kb_ingest", "kb_refresh", "kb_reindex"}
    if isinstance(metadata, dict) and "budget_context" in metadata and operation not in budget_context_operations:
        if "budget_context" in payload and payload["budget_context"] != metadata["budget_context"]:
            raise ValueError("Job config budget_context conflicts with job metadata")
        payload["budget_context"] = metadata["budget_context"]
    else:
        payload.pop("budget_context", None)
    return payload


class BatchJobWorker(PollingWorker):
    """
    Worker that processes batch jobs for a tenant.

    Polls for pending batch jobs and processes them.
    Uses the TENANT environment variable to connect to the correct
    tenant database.

    Async tool/sub-agent jobs (tool_async, sub_agent_async) are dispatched as
    fire-and-forget asyncio tasks so they can run for minutes without blocking
    the poll loop. Regular batch completions are awaited inline.

    Usage:
        # Set environment and run
        export TENANT=acme-corp
        uv run python -m framework.workers.batch_worker

        # Or in code:
        worker = BatchJobWorker()
        await worker.start()
    """

    poll_interval: float = DEFAULT_BATCH_WORKER_POLL_INTERVAL_SECONDS

    def __init__(
        self,
        tenant: str | None = None,
        *,
        background_capacity: BatchJobBackgroundCapacity | None = None,
    ) -> None:
        super().__init__(tenant)
        self.poll_interval = batch_worker_poll_interval_seconds()
        self._async_job_tasks: dict[str, asyncio.Task] = {}
        self._background_capacity = background_capacity or get_batch_job_background_capacity()
        self._capacity_deferred_during_poll = False
        self._goal_reconcile_interval_seconds = _positive_float_env(
            "GOAL_CONTINUATION_RECONCILE_INTERVAL_SECONDS",
            DEFAULT_GOAL_RECONCILE_INTERVAL_SECONDS,
        )
        self._next_goal_reconcile_at = 0.0

    def _reap_finished_tasks(self) -> None:
        finished = [jid for jid, t in self._async_job_tasks.items() if t.done()]
        for jid in finished:
            task = self._async_job_tasks.pop(jid)
            if not task.cancelled() and task.exception():
                logger.error(
                    "Async job task failed with unhandled exception",
                    extra={"job_id": jid, "error": str(task.exception())},
                )

    async def _mark_dispatch_failed(
        self,
        job_id: str,
        error: str,
        claim_generation: int = 0,
        on_preclaim_failure: Callable[[str], Awaitable[bool]] | None = None,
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
        claim_generation: int = 0,
        on_preclaim_failure: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        try:
            await awaitable_factory()
        except asyncio.CancelledError:
            raise
        # Expected operational failures are terminalized without surfacing a
        # second task-level error.
        except _DISPATCH_FAILURE_ERRORS as exc:
            logger.error(
                "Background batch job failed before processor handled it",
                event="batch_job_preclaim_failed",
                data={
                    "job_id": job_id,
                    "operation": operation,
                    "tenant": self.tenant,
                    "error_type": type(exc).__name__,
                },
                exc_info=True,
            )
            await self._mark_dispatch_failed(job_id, str(exc), claim_generation, on_preclaim_failure)
        # A processor normally owns terminal state after ``mark_processing``.
        # If it raises before claiming, however, the row is still queued and the
        # next poll would dispatch it forever. Best-effort terminalization is
        # safe in both cases because the transition is fenced to the exact
        # queued claim generation this worker observed. The structured log
        # keeps programming and validation defects visible without a duplicate
        # task-reaper error.
        except Exception as exc:
            logger.error(
                "Background batch job raised before processor handled it",
                event="batch_job_preclaim_unhandled",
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
        task_name: str,
        awaitable_factory: Callable[[], Awaitable[Any]],
        claim_generation: int = 0,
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
            task = asyncio.create_task(runner, name=task_name, context=job_capacity_context(job_id, lease))
            task.add_done_callback(lambda _task, capacity_lease=lease: capacity_lease.release())
        except BaseException:
            if runner is not None:
                runner.close()
            lease.release()
            raise
        self._async_job_tasks[job_id] = task
        return True

    async def shutdown_background_tasks(self, timeout_seconds: float = 5.0) -> None:
        """Cancel in-flight async jobs owned by this worker during process shutdown."""
        self._background_capacity.finish_tenant_poll(tenant=self.tenant, keep_waiting=False)
        self._reap_finished_tasks()
        active_tasks = [task for task in self._async_job_tasks.values() if not task.done()]
        if not active_tasks:
            return
        for task in active_tasks:
            task.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(*active_tasks, return_exceptions=True), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            logger.warning(
                "Timed out waiting for background batch tasks to stop",
                extra={
                    "tenant": self.tenant,
                    "active_tasks": sum(1 for task in active_tasks if not task.done()),
                    "timeout_seconds": timeout_seconds,
                },
            )
        finally:
            self._reap_finished_tasks()

    async def poll(self) -> None:
        """Check for and process pending batch jobs."""
        tags = [f"tenant:{self.tenant}"]
        _metrics.increment("worker.batch.poll", tags=tags)
        self._capacity_deferred_during_poll = False
        try:
            self._reap_finished_tasks()

            recovered_batch_jobs = await recover_stale_batch_jobs(tenant_id=self.tenant)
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
                    extra={"tenant": self.tenant, "recovered_jobs": recovered_jobs},
                )

            submitted_claims = await claim_submitted_provider_jobs(tenant_id=self.tenant)
            for claim in submitted_claims:
                try:
                    await self._poll_provider_job(claim)
                except Exception as exc:
                    logger.error(
                        f"Submitted provider batch job failed in worker polling: {exc}",
                        exc_info=True,
                        extra={"job_id": claim.ownership.job_id, "tenant": self.tenant, "error": str(exc)},
                    )
                    _metrics.increment(
                        "worker.batch.provider_jobs_poll_failed",
                        tags=[f"tenant:{self.tenant}", "reason:error"],
                    )

            # Get pending jobs for this tenant
            pending_jobs = await get_pending_jobs(tenant_id=self.tenant, include_request_payload=False)

            if pending_jobs:
                oldest_created_at = min(job["created_at"] for job in pending_jobs)
                _metrics.histogram(
                    "worker.batch.oldest_queue_age_ms",
                    max(0.0, (utc_now_aware() - oldest_created_at).total_seconds() * 1000.0),
                    tags=tags,
                )
                logger.info(f"Found {len(pending_jobs)} pending batch job(s) for tenant '{self.tenant}'")
                for job in pending_jobs:
                    await self._process_job(job)
            else:
                logger.debug(f"No pending batch jobs for tenant '{self.tenant}'")

            if time.monotonic() >= self._next_goal_reconcile_at:
                self._next_goal_reconcile_at = time.monotonic() + self._goal_reconcile_interval_seconds
                try:
                    reconciled = await reconcile_stale_goal_continuations()
                    if reconciled.closed or reconciled.reassessed:
                        logger.warning(
                            "Reconciled stale goal continuations",
                            extra={
                                "tenant": self.tenant,
                                "scanned": reconciled.scanned,
                                "closed": reconciled.closed,
                                "reassessed": reconciled.reassessed,
                                "orphaned_waits": reconciled.orphaned_waits,
                            },
                        )
                except Exception as exc:  # noqa: BLE001 - reconciliation must not stop batch dispatch.
                    logger.error(
                        "Stale goal continuation reconciliation failed",
                        exc_info=True,
                        extra={"tenant": self.tenant, "error": str(exc)},
                    )

        except Exception as e:
            logger.error(f"Error polling for batch jobs: {e}", exc_info=True)
        finally:
            self._background_capacity.finish_tenant_poll(
                tenant=self.tenant,
                keep_waiting=self._capacity_deferred_during_poll,
            )

    async def _process_job(self, job: dict[str, Any]) -> None:
        """
        Process a single batch job.

        Args:
            job: Job record from the database
        """
        job_id = job.get("id")
        if not job_id:
            logger.error("Job missing id, skipping")
            return

        metadata = job.get("metadata")
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except (json.JSONDecodeError, TypeError) as e:
                logger.warning(f"Failed to parse job metadata as JSON: {e}", extra={"job_id": job_id})
        operation = metadata.get("operation") if isinstance(metadata, dict) else None

        on_preclaim_failure: Callable[[str], Awaitable[bool]] | None = None
        try:
            claim_generation = job.get("claim_generation", 0)
            if type(claim_generation) is not int or claim_generation < 0:
                raise ValueError("Batch job claim_generation must be a non-negative integer")
            if operation == "evaluation_run":
                config = metadata.get("config") if isinstance(metadata, dict) else None
                run_id = config.get("run_id") if isinstance(config, dict) else None
                if isinstance(run_id, str):

                    async def fail_evaluation_run(error: str) -> bool:
                        from framework.services.evaluation_run_service import EvaluationRunService

                        return await EvaluationRunService.fail_run(
                            run_id=run_id,
                            job_id=job_id,
                            error=redact_text(error, max_chars=500),
                            failed_claim_generation=claim_generation,
                        )

                    on_preclaim_failure = fail_evaluation_run
            request_payload = _request_payload_from_job(job, metadata if isinstance(metadata, dict) else None)
            if operation == "kb_ingest":
                from framework.batch.processor import process_kb_ingest_job

                dispatched = self._dispatch_background_job(
                    job_id=job_id,
                    claim_generation=claim_generation,
                    operation="kb_ingest",
                    task_name=f"kb_ingest_{job_id}",
                    awaitable_factory=lambda: process_kb_ingest_job(
                        job_id=job_id,
                        request_payload=request_payload,
                        tenant_id=self.tenant,
                    ),
                )
                if dispatched:
                    logger.info("Dispatched KB ingest job", extra={"job_id": job_id, "tenant": self.tenant})
            elif operation == "kb_create":
                if not isinstance(request_payload.get("operation_id"), str):
                    raise ValueError("KB creation job is missing operation_id")
                from framework.knowledge.creation import creation_operations_enabled, process_kb_creation_job

                if not creation_operations_enabled():
                    logger.info(
                        "Deferring KB creation job while lifecycle capability is disabled",
                        extra={"job_id": job_id, "tenant": self.tenant},
                    )
                    return

                async def run_kb_creation() -> None:
                    scope_snapshot = require_runtime_scope_snapshot(request_payload, owner="KB creation job")
                    user_id = require_non_empty_str(job.get("created_by_user_id"), "user_id")
                    principal_token = current_auth_principal.set(
                        build_internal_proxy_principal(
                            tenant_id=require_non_empty_str(self.tenant, "tenant_id"),
                            user_id=user_id,
                            runtime_scope_snapshot=scope_snapshot,
                        )
                    )
                    try:
                        await process_kb_creation_job(
                            job_id=job_id,
                            operation_id=request_payload["operation_id"],
                            tenant_id=self.tenant,
                        )
                    finally:
                        current_auth_principal.reset(principal_token)

                dispatched = self._dispatch_background_job(
                    job_id=job_id,
                    claim_generation=claim_generation,
                    operation="kb_create",
                    task_name=f"kb_create_{job_id}",
                    awaitable_factory=run_kb_creation,
                )
                if dispatched:
                    logger.info("Dispatched KB creation job", extra={"job_id": job_id, "tenant": self.tenant})
            elif operation in ("kb_refresh", "kb_reindex"):
                dispatched = self._dispatch_background_job(
                    job_id=job_id,
                    claim_generation=claim_generation,
                    operation=operation,
                    task_name=f"{operation}_{job_id}",
                    awaitable_factory=lambda: process_kb_index_job(
                        job_id=job_id,
                        request_payload=request_payload,
                        tenant_id=self.tenant,
                        operation=operation,
                    ),
                )
                if dispatched:
                    logger.info(
                        "Dispatched KB index job",
                        extra={"job_id": job_id, "operation": operation, "tenant": self.tenant},
                    )
            elif operation == "system_kb_reindex":
                from framework.knowledge.system_kb_reindex_job import process_system_kb_reindex_job

                dispatched = self._dispatch_background_job(
                    job_id=job_id,
                    claim_generation=claim_generation,
                    operation="system_kb_reindex",
                    task_name=f"system_kb_reindex_{job_id}",
                    awaitable_factory=lambda: process_system_kb_reindex_job(
                        job_id=job_id,
                        request_payload=request_payload,
                        tenant_id=self.tenant,
                    ),
                )
                if dispatched:
                    logger.info("Dispatched system KB reindex job", extra={"job_id": job_id, "tenant": self.tenant})
            elif operation == "slide_deck_prepare":
                from framework.services.slide_deck_jobs import process_slide_deck_job

                self._dispatch_background_job(
                    job_id=job_id,
                    claim_generation=claim_generation,
                    operation=operation,
                    task_name=f"slide_deck_prepare_{job_id}",
                    awaitable_factory=lambda: process_slide_deck_job(
                        job_id=job_id,
                        request_payload=request_payload,
                        tenant_id=self.tenant,
                    ),
                )
            elif operation == "agent_lab_recommendation":
                if not is_model_catalog_ready() and not is_initial_catalog_refresh_complete():
                    logger.debug(
                        "Deferring Agent Lab recommendation until the model catalog is ready",
                        extra={"job_id": job_id, "tenant": self.tenant},
                    )
                    return
                from framework.services.agent_lab_recommendation_jobs import process_agent_lab_recommendation_job

                dispatched = self._dispatch_background_job(
                    job_id=job_id,
                    claim_generation=claim_generation,
                    operation=operation,
                    task_name=f"agent_lab_recommendation_{job_id}",
                    awaitable_factory=lambda: process_agent_lab_recommendation_job(
                        job_id=job_id,
                        request_payload=request_payload,
                        tenant_id=self.tenant,
                        budget_context=(metadata.get("budget_context") if isinstance(metadata, dict) else None),
                    ),
                )
                if dispatched:
                    logger.info(
                        "Dispatched Agent Lab recommendation job",
                        extra={"job_id": job_id, "tenant": self.tenant},
                    )
            elif operation == "evaluation_run":
                from app.endpoints.evals import process_evaluation_run_job

                dispatched = self._dispatch_background_job(
                    job_id=job_id,
                    claim_generation=claim_generation,
                    operation=operation,
                    task_name=f"evaluation_run_{job_id}",
                    on_preclaim_failure=on_preclaim_failure,
                    awaitable_factory=lambda: process_evaluation_run_job(
                        job_id=job_id,
                        request_payload=request_payload,
                        budget_context=(metadata.get("budget_context") if isinstance(metadata, dict) else None),
                        tenant_id=self.tenant,
                        user_id=job.get("created_by_user_id"),
                    ),
                )
                if dispatched:
                    logger.info(
                        "Dispatched evaluation run",
                        event="evaluation_run_dispatched",
                        data={"job_id": job_id, "tenant": self.tenant},
                    )
            elif operation == "slack_turn":
                from framework.slack.jobs import process_slack_turn_job

                slack_request_payload = dict(request_payload)
                slack_request_payload.pop("runtime_scope_snapshot", None)
                self._dispatch_background_job(
                    job_id=job_id,
                    claim_generation=claim_generation,
                    operation=operation,
                    task_name=f"slack_turn_{job_id}",
                    awaitable_factory=lambda: process_slack_turn_job(
                        job_id=job_id, tenant_id=self.tenant, request_payload=slack_request_payload
                    ),
                )
            elif operation in ASYNC_JOB_OPERATIONS:
                async_request_payload = dict(request_payload)
                async_request_payload["operation"] = operation
                dispatched = self._dispatch_background_job(
                    job_id=job_id,
                    claim_generation=claim_generation,
                    operation=operation,
                    task_name=f"async_job_{job_id}",
                    awaitable_factory=lambda: process_async_job(
                        job_id=job_id,
                        request_payload=async_request_payload,
                        tenant_id=self.tenant,
                        user_id=job.get("created_by_user_id"),
                    ),
                )
                if dispatched:
                    logger.info(
                        "Dispatched async job as background task",
                        event="batch_job_async_dispatched",
                        data={"job_id": job_id, "operation": operation, "tenant": self.tenant},
                    )
            elif operation in _ROOT_FOLLOW_UP_OPERATIONS:
                artifact_goal_request_payload = dict(request_payload)
                artifact_goal_request_payload["operation"] = operation
                dispatched = self._dispatch_background_job(
                    job_id=job_id,
                    claim_generation=claim_generation,
                    operation=operation,
                    task_name=f"artifact_goal_job_{job_id}",
                    awaitable_factory=lambda: process_artifact_goal_follow_up_job(
                        job_id=job_id,
                        request_payload=artifact_goal_request_payload,
                        tenant_id=self.tenant,
                        user_id=job.get("created_by_user_id"),
                    ),
                )
                if dispatched:
                    logger.info(
                        "Dispatched artifact goal job as background task",
                        extra={"job_id": job_id, "operation": operation, "tenant": self.tenant},
                    )
            elif isinstance(request_payload, dict) and is_provider_batch_request(request_payload):
                await process_provider_batch_submission(
                    job_id=job_id,
                    request_payload=request_payload,
                    tenant_id=self.tenant,
                    user_id=job.get("created_by_user_id"),
                )
                _metrics.increment("worker.batch.provider_jobs_submitted", tags=[f"tenant:{self.tenant}"])
            else:
                await process_batch_job(
                    job_id=job_id,
                    request_payload=request_payload,
                    tenant_id=self.tenant,
                    user_id=job.get("created_by_user_id"),
                )
                _metrics.increment("worker.batch.jobs_processed", tags=[f"tenant:{self.tenant}"])
        # Same operational failure surface as _run_background_job. Programming
        # bugs propagate so the worker's polling loop can log them via its own
        # except handler.
        except _DISPATCH_FAILURE_ERRORS as exc:
            logger.error(
                f"Batch job {job_id} failed in worker dispatch: {exc}",
                exc_info=True,
                extra={"job_id": job_id, "tenant": self.tenant, "error": str(exc)},
            )
            _metrics.increment("worker.batch.jobs_failed", tags=[f"tenant:{self.tenant}", "reason:error"])
            await self._mark_dispatch_failed(job_id, str(exc), claim_generation, on_preclaim_failure)

    async def _poll_provider_job(self, claim: SubmittedProviderJobClaim) -> None:
        job = claim.job
        raw_metadata = job.get("metadata")
        metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
        request_payload = _request_payload_from_job(job, metadata)
        raw_owner_user_id = job.get("created_by_user_id")
        owner_user_id = raw_owner_user_id if isinstance(raw_owner_user_id, str) and raw_owner_user_id else None
        await poll_submitted_provider_batch_job(
            ownership=claim.ownership,
            request_payload=request_payload,
            metadata=metadata,
            tenant_id=self.tenant,
            owner_user_id=owner_user_id,
            job_created_at=job.get("created_at"),
        )


class SingleBatchJobWorker(TenantWorker):
    """
    Worker that processes a single batch job and exits.

    Useful for ECS tasks where each task processes one job.
    Reads JOB_ID from environment in addition to TENANT.

    Usage:
        export TENANT=acme-corp
        export JOB_ID=job-12345
        uv run python -m framework.workers.batch_worker --single
    """

    def __init__(self, tenant: str | None = None, job_id: str | None = None):
        """
        Initialize the worker.

        Args:
            tenant: Optional tenant name (defaults to TENANT env var)
            job_id: Optional job ID (defaults to JOB_ID env var)
        """
        super().__init__(tenant)
        self.job_id = job_id or os.environ.get("JOB_ID")
        if not self.job_id:
            raise ValueError("No job ID provided. Set JOB_ID environment variable.")

    async def run(self) -> None:
        """Process the single job."""
        from framework.batch.job_store import get_status

        logger.info(f"Processing single batch job {self.job_id} for tenant '{self.tenant}'")

        # Get the job
        job = await get_status(self.job_id)
        if not job:
            raise ValueError(f"Job {self.job_id} not found")

        # Process using the same logic as BatchJobWorker
        worker = BatchJobWorker(tenant=self.tenant)
        await worker._process_job(job)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Batch Job Worker")
    parser.add_argument("--single", action="store_true", help="Process a single job (requires JOB_ID env var) and exit")
    parser.add_argument(
        "--max-iterations", type=int, default=None, help="Maximum number of poll iterations (default: run forever)"
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=CLI_DEFAULT_BATCH_WORKER_POLL_INTERVAL_SECONDS,
        help="Seconds between poll iterations for CLI workers (default: 10)",
    )
    return parser


# CLI entry point
if __name__ == "__main__":
    parser = _build_arg_parser()

    args = parser.parse_args()

    if args.single:
        worker = SingleBatchJobWorker()
    else:
        worker = BatchJobWorker()
        if args.max_iterations:
            worker.max_iterations = args.max_iterations
        if args.poll_interval:
            worker.poll_interval = args.poll_interval

    worker.run_sync()
