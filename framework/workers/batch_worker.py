"""
Batch Job Worker for AgentFlow.

Processes batch jobs for a specific tenant

Can be run as:
    TENANT=acme-corp uv run python -m framework.workers.batch_worker

Or deployed as an ECS task with TENANT environment override.
"""

import argparse
import asyncio
from collections.abc import Awaitable
import json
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
    get_pending_jobs,
    get_submitted_provider_jobs,
    mark_failed,
    mark_processing,
    recover_stale_async_jobs,
    recover_stale_batch_jobs,
)
from framework.batch.processor import (
    poll_submitted_provider_batch_job,
    process_artifact_goal_follow_up_job,
    process_async_job,
    process_batch_job,
    process_kb_refresh_job,
    process_provider_batch_submission,
)
from framework.batch.provider_batches import ProviderBatchError, is_provider_batch_request
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import MetricsClient
from framework.services.goal_continuation_reconciliation import reconcile_stale_goal_continuations
from framework.workers.base import PollingWorker, TenantWorker

logger = get_logger()
_metrics = MetricsClient.get()
DEFAULT_MAX_BACKGROUND_TASKS = 20
DEFAULT_BATCH_WORKER_POLL_INTERVAL_SECONDS = 2.0
DEFAULT_GOAL_RECONCILE_INTERVAL_SECONDS = 60.0
CLI_DEFAULT_BATCH_WORKER_POLL_INTERVAL_SECONDS = 10.0
_DISPATCH_FAILURE_ERRORS = (AgentRegistryUnavailable, ConnectionError, ProviderBatchError, TimeoutError)
_ARTIFACT_GOAL_OPERATIONS = frozenset(
    {
        ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
        GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION,
    }
)


def _positive_int_env(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError:
        logger.warning(f"Ignoring invalid integer value for {name}: {value!r}")
        return default
    return max(1, parsed)


def _positive_float_env(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        parsed = float(value)
    except ValueError:
        logger.warning(f"Ignoring invalid numeric value for {name}: {value!r}")
        return default
    return max(0.1, parsed)


def batch_worker_poll_interval_seconds() -> float:
    return _positive_float_env("BATCH_WORKER_POLL_INTERVAL_SECONDS", DEFAULT_BATCH_WORKER_POLL_INTERVAL_SECONDS)


def _request_payload_from_job(job: dict[str, Any], metadata: dict[str, Any] | None) -> dict[str, Any]:
    request_payload = job.get("request_payload")
    if isinstance(request_payload, dict):
        return dict(request_payload)
    config = metadata.get("config") if isinstance(metadata, dict) else None
    return dict(config) if isinstance(config, dict) else {}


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

    def __init__(self, tenant: str | None = None) -> None:
        super().__init__(tenant)
        self.poll_interval = batch_worker_poll_interval_seconds()
        self._async_job_tasks: dict[str, asyncio.Task] = {}
        self._max_background_tasks = _positive_int_env(
            "BATCH_WORKER_MAX_BACKGROUND_TASKS", DEFAULT_MAX_BACKGROUND_TASKS
        )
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

    def _has_background_capacity(self) -> bool:
        return sum(1 for task in self._async_job_tasks.values() if not task.done()) < self._max_background_tasks

    async def _mark_dispatch_failed(self, job_id: str, error: str) -> None:
        try:
            ownership = await mark_processing(job_id)
        except Exception as exc:  # noqa: BLE001 - terminal recovery must be best-effort and observable.
            logger.error(
                "Failed to reacquire batch job before marking dispatch failure",
                exc_info=True,
                extra={"job_id": job_id, "tenant": self.tenant, "error": str(exc), "stage": "mark_processing"},
            )
            _metrics.increment(
                "worker.batch.mark_failed_recovery_failed",
                tags=[f"tenant:{self.tenant}", "stage:mark_processing"],
            )
            return
        if ownership is not None:
            try:
                await mark_failed(ownership, error)
            except Exception as exc:  # noqa: BLE001 - terminal recovery must be best-effort and observable.
                logger.error(
                    "Failed to mark reacquired batch job failed after dispatch error",
                    exc_info=True,
                    extra={"job_id": job_id, "tenant": self.tenant, "error": str(exc), "stage": "final_mark_failed"},
                )
                _metrics.increment(
                    "worker.batch.mark_failed_recovery_failed",
                    tags=[f"tenant:{self.tenant}", "stage:final_mark_failed"],
                )

    async def _run_background_job(self, job_id: str, operation: str, coro: Awaitable[Any]) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        # Only operational dispatch failures are terminalized here. Programming
        # bugs and broad validation errors must surface as task exceptions so
        # `_reap_finished_tasks` can log them without hiding the defect.
        except _DISPATCH_FAILURE_ERRORS as exc:
            logger.error(
                "Background batch job failed before processor handled it",
                exc_info=True,
                extra={"job_id": job_id, "operation": operation, "tenant": self.tenant, "error": str(exc)},
            )
            await self._mark_dispatch_failed(job_id, str(exc))

    async def shutdown_background_tasks(self, timeout_seconds: float = 5.0) -> None:
        """Cancel in-flight async jobs owned by this worker during process shutdown."""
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
        try:
            self._reap_finished_tasks()

            await recover_stale_batch_jobs(tenant_id=self.tenant)
            recovered_jobs = await recover_stale_async_jobs(tenant_id=self.tenant)
            if recovered_jobs:
                logger.warning(
                    "Recovered stale async batch jobs",
                    extra={"tenant": self.tenant, "recovered_jobs": recovered_jobs},
                )

            submitted_jobs = await get_submitted_provider_jobs(tenant_id=self.tenant, include_request_payload=False)
            for job in submitted_jobs:
                try:
                    await self._poll_provider_job(job)
                except Exception as exc:
                    logger.error(
                        f"Submitted provider batch job failed in worker polling: {exc}",
                        exc_info=True,
                        extra={"job_id": job.get("id"), "tenant": self.tenant, "error": str(exc)},
                    )
                    _metrics.increment(
                        "worker.batch.provider_jobs_poll_failed",
                        tags=[f"tenant:{self.tenant}", "reason:error"],
                    )

            # Get pending jobs for this tenant
            pending_jobs = await get_pending_jobs(tenant_id=self.tenant, include_request_payload=False)

            if pending_jobs:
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

        try:
            request_payload = _request_payload_from_job(job, metadata if isinstance(metadata, dict) else None)
            if operation == "kb_ingest":
                if job_id in self._async_job_tasks and not self._async_job_tasks[job_id].done():
                    return
                if not self._has_background_capacity():
                    logger.info(
                        "Deferring KB ingest job because background task capacity is full",
                        extra={
                            "job_id": job_id,
                            "tenant": self.tenant,
                            "active_tasks": len(self._async_job_tasks),
                            "max_tasks": self._max_background_tasks,
                        },
                    )
                    return
                from framework.batch.processor import process_kb_ingest_job

                task = asyncio.create_task(
                    self._run_background_job(
                        job_id,
                        "kb_ingest",
                        process_kb_ingest_job(
                            job_id=job_id,
                            request_payload=request_payload if isinstance(request_payload, dict) else {},
                            tenant_id=self.tenant,
                        ),
                    ),
                    name=f"kb_ingest_{job_id}",
                )
                self._async_job_tasks[job_id] = task
                logger.info("Dispatched KB ingest job", extra={"job_id": job_id, "tenant": self.tenant})
            elif operation == "kb_create":
                if job_id in self._async_job_tasks and not self._async_job_tasks[job_id].done():
                    return
                if not self._has_background_capacity():
                    return
                if not isinstance(request_payload, dict) or not isinstance(request_payload.get("operation_id"), str):
                    raise ValueError("KB creation job is missing operation_id")
                from framework.knowledge.creation import creation_operations_enabled, process_kb_creation_job

                if not creation_operations_enabled():
                    logger.info(
                        "Deferring KB creation job while lifecycle capability is disabled",
                        extra={"job_id": job_id, "tenant": self.tenant},
                    )
                    return
                task = asyncio.create_task(
                    self._run_background_job(
                        job_id,
                        "kb_create",
                        process_kb_creation_job(
                            job_id=job_id,
                            operation_id=request_payload["operation_id"],
                            tenant_id=self.tenant,
                        ),
                    ),
                    name=f"kb_create_{job_id}",
                )
                self._async_job_tasks[job_id] = task
                logger.info("Dispatched KB creation job", extra={"job_id": job_id, "tenant": self.tenant})
            elif operation == "kb_refresh":
                if job_id in self._async_job_tasks and not self._async_job_tasks[job_id].done():
                    return
                if not self._has_background_capacity():
                    logger.info(
                        "Deferring KB refresh job because background task capacity is full",
                        extra={
                            "job_id": job_id,
                            "tenant": self.tenant,
                            "active_tasks": len(self._async_job_tasks),
                            "max_tasks": self._max_background_tasks,
                        },
                    )
                    return

                task = asyncio.create_task(
                    self._run_background_job(
                        job_id,
                        "kb_refresh",
                        process_kb_refresh_job(
                            job_id=job_id,
                            request_payload=request_payload if isinstance(request_payload, dict) else {},
                            tenant_id=self.tenant,
                        ),
                    ),
                    name=f"kb_refresh_{job_id}",
                )
                self._async_job_tasks[job_id] = task
                logger.info("Dispatched KB refresh job", extra={"job_id": job_id, "tenant": self.tenant})
            elif operation == "system_kb_reindex":
                if job_id in self._async_job_tasks and not self._async_job_tasks[job_id].done():
                    return
                if not self._has_background_capacity():
                    logger.info(
                        "Deferring system KB reindex because background task capacity is full",
                        extra={
                            "job_id": job_id,
                            "tenant": self.tenant,
                            "active_tasks": len(self._async_job_tasks),
                            "max_tasks": self._max_background_tasks,
                        },
                    )
                    return

                from framework.knowledge.system_kb_reindex_job import process_system_kb_reindex_job

                task = asyncio.create_task(
                    self._run_background_job(
                        job_id,
                        "system_kb_reindex",
                        process_system_kb_reindex_job(
                            job_id=job_id,
                            request_payload=request_payload if isinstance(request_payload, dict) else {},
                            tenant_id=self.tenant,
                        ),
                    ),
                    name=f"system_kb_reindex_{job_id}",
                )
                self._async_job_tasks[job_id] = task
                logger.info("Dispatched system KB reindex job", extra={"job_id": job_id, "tenant": self.tenant})
            elif operation in ASYNC_JOB_OPERATIONS:
                if job_id in self._async_job_tasks and not self._async_job_tasks[job_id].done():
                    return
                if not self._has_background_capacity():
                    logger.info(
                        "Deferring async job because background task capacity is full",
                        extra={
                            "job_id": job_id,
                            "operation": operation,
                            "tenant": self.tenant,
                            "active_tasks": len(self._async_job_tasks),
                            "max_tasks": self._max_background_tasks,
                        },
                    )
                    return
                async_request_payload = dict(request_payload) if isinstance(request_payload, dict) else {}
                async_request_payload["operation"] = operation
                task = asyncio.create_task(
                    self._run_background_job(
                        job_id,
                        operation,
                        process_async_job(
                            job_id=job_id,
                            request_payload=async_request_payload,
                            tenant_id=self.tenant,
                            user_id=job.get("created_by_user_id"),
                        ),
                    ),
                    name=f"async_job_{job_id}",
                )
                self._async_job_tasks[job_id] = task
                logger.info(
                    "Dispatched async job as background task",
                    extra={"job_id": job_id, "operation": operation, "tenant": self.tenant},
                )
            elif operation in _ARTIFACT_GOAL_OPERATIONS:
                if job_id in self._async_job_tasks and not self._async_job_tasks[job_id].done():
                    return
                if not self._has_background_capacity():
                    logger.info(
                        "Deferring artifact goal job because background task capacity is full",
                        extra={
                            "job_id": job_id,
                            "operation": operation,
                            "tenant": self.tenant,
                            "active_tasks": len(self._async_job_tasks),
                            "max_tasks": self._max_background_tasks,
                        },
                    )
                    return
                artifact_goal_request_payload = dict(request_payload) if isinstance(request_payload, dict) else {}
                artifact_goal_request_payload["operation"] = operation
                task = asyncio.create_task(
                    self._run_background_job(
                        job_id,
                        operation,
                        process_artifact_goal_follow_up_job(
                            job_id=job_id,
                            request_payload=artifact_goal_request_payload,
                            tenant_id=self.tenant,
                            user_id=job.get("created_by_user_id"),
                        ),
                    ),
                    name=f"artifact_goal_job_{job_id}",
                )
                self._async_job_tasks[job_id] = task
                logger.info(
                    "Dispatched artifact goal job as background task",
                    extra={"job_id": job_id, "operation": operation, "tenant": self.tenant},
                )
            elif isinstance(request_payload, dict) and is_provider_batch_request(request_payload):
                await process_provider_batch_submission(
                    job_id=job_id,
                    request_payload=request_payload,
                    tenant_id=self.tenant,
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
            await self._mark_dispatch_failed(job_id, str(exc))

    async def _poll_provider_job(self, job: dict[str, Any]) -> None:
        job_id = job.get("id")
        if not job_id:
            logger.error("Submitted provider batch job missing id, skipping")
            return
        metadata = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
        request_payload = _request_payload_from_job(job, metadata)
        await poll_submitted_provider_batch_job(
            job_id=job_id,
            request_payload=request_payload,
            metadata=metadata,
            tenant_id=self.tenant,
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
