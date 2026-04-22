"""
Batch Job Worker for AgentFlow.

Processes batch jobs for a specific tenant

Can be run as:
    TENANT=acme-corp uv run python -m framework.workers.batch_worker

Or deployed as an ECS task with TENANT environment override.
"""

import asyncio
import json
import os
from typing import Any

from framework.batch.job_store import (
    get_pending_jobs,
    mark_failed,
    mark_processing,
    recover_stale_async_jobs,
    recover_stale_batch_jobs,
)
from framework.batch.processor import process_async_job, process_batch_job
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import MetricsClient
from framework.workers.base import PollingWorker, TenantWorker

logger = get_logger()
_metrics = MetricsClient.get()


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

    poll_interval: int = 10  # Check for new jobs every 10 seconds

    def __init__(self, tenant: str | None = None) -> None:
        super().__init__(tenant)
        self._async_job_tasks: dict[str, asyncio.Task] = {}

    def _reap_finished_tasks(self) -> None:
        finished = [jid for jid, t in self._async_job_tasks.items() if t.done()]
        for jid in finished:
            task = self._async_job_tasks.pop(jid)
            if not task.cancelled() and task.exception():
                logger.error(
                    "Async job task failed with unhandled exception",
                    extra={"job_id": jid, "error": str(task.exception())},
                )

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

            # Get pending jobs for this tenant
            pending_jobs = await get_pending_jobs(tenant_id=self.tenant)

            if not pending_jobs:
                logger.debug(f"No pending batch jobs for tenant '{self.tenant}'")
                return

            logger.info(f"Found {len(pending_jobs)} pending batch job(s) for tenant '{self.tenant}'")

            for job in pending_jobs:
                await self._process_job(job)

        except Exception as e:
            logger.error(f"Error polling for batch jobs: {e}", exc_info=True)

    async def _process_job(self, job: dict[str, Any]) -> None:
        """
        Process a single batch job.

        Args:
            job: Job record from the database
        """
        job_id = job.get("job_id")
        if not job_id:
            logger.error("Job missing job_id, skipping")
            return

        metadata = job.get("metadata")
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except (json.JSONDecodeError, TypeError) as e:
                logger.warning(f"Failed to parse job metadata as JSON: {e}", extra={"job_id": job_id})
        operation = metadata.get("operation") if isinstance(metadata, dict) else None

        try:
            request_payload = job.get("request_payload", {})
            if operation == "kb_ingest":
                if job_id in self._async_job_tasks and not self._async_job_tasks[job_id].done():
                    return
                from framework.batch.processor import process_kb_ingest_job

                task = asyncio.create_task(
                    process_kb_ingest_job(
                        job_id=job_id,
                        request_payload=request_payload if isinstance(request_payload, dict) else {},
                        tenant_id=self.tenant,
                    ),
                    name=f"kb_ingest_{job_id}",
                )
                self._async_job_tasks[job_id] = task
                logger.info("Dispatched KB ingest job", extra={"job_id": job_id, "tenant": self.tenant})
            elif operation in {"sub_agent_async", "tool_async"}:
                if job_id in self._async_job_tasks and not self._async_job_tasks[job_id].done():
                    return
                async_request_payload = dict(request_payload) if isinstance(request_payload, dict) else {}
                async_request_payload["operation"] = operation
                task = asyncio.create_task(
                    process_async_job(
                        job_id=job_id,
                        request_payload=async_request_payload,
                        tenant_id=self.tenant,
                        user_id=job.get("created_by_user_id"),
                    ),
                    name=f"async_job_{job_id}",
                )
                self._async_job_tasks[job_id] = task
                logger.info(
                    "Dispatched async job as background task",
                    extra={"job_id": job_id, "operation": operation, "tenant": self.tenant},
                )
            else:
                await asyncio.wait_for(
                    process_batch_job(
                        job_id=job_id,
                        request_payload=request_payload,
                        tenant_id=self.tenant,
                        user_id=job.get("created_by_user_id"),
                    ),
                    timeout=600,  # 10 minute timeout per batch job
                )
                _metrics.increment("worker.batch.jobs_processed", tags=[f"tenant:{self.tenant}"])
        except asyncio.TimeoutError:
            logger.error(
                f"Batch job {job_id} timed out after 600s",
                extra={"job_id": job_id, "tenant": self.tenant},
            )
            await mark_failed(job_id, "Batch job timed out after 600s")
            _metrics.increment("worker.batch.jobs_failed", tags=[f"tenant:{self.tenant}", "reason:timeout"])
        except Exception as exc:
            logger.error(
                f"Batch job {job_id} failed in worker dispatch: {exc}",
                exc_info=True,
                extra={"job_id": job_id, "tenant": self.tenant, "error": str(exc)},
            )
            _metrics.increment("worker.batch.jobs_failed", tags=[f"tenant:{self.tenant}", "reason:error"])
            failed = await mark_failed(job_id, str(exc))
            if not failed:
                started = await mark_processing(job_id)
                if started:
                    await mark_failed(job_id, str(exc))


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
        from framework.batch.job_store import get_job

        logger.info(f"Processing single batch job {self.job_id} for tenant '{self.tenant}'")

        # Get the job
        job = await get_job(self.job_id)
        if not job:
            raise ValueError(f"Job {self.job_id} not found")

        # Process using the same logic as BatchJobWorker
        worker = BatchJobWorker(tenant=self.tenant)
        await worker._process_job(job)


# CLI entry point
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Batch Job Worker")
    parser.add_argument("--single", action="store_true", help="Process a single job (requires JOB_ID env var) and exit")
    parser.add_argument(
        "--max-iterations", type=int, default=None, help="Maximum number of poll iterations (default: run forever)"
    )
    parser.add_argument("--poll-interval", type=int, default=10, help="Seconds between poll iterations (default: 10)")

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
