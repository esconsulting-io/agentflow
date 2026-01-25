"""
Batch Job Worker for AgentFlow.

Processes batch jobs for a specific tenant

Can be run as:
    TENANT=acme-corp python -m framework.workers.batch_worker

Or deployed as an ECS task with TENANT environment override.
"""

import os
from typing import Optional, Any

from framework.workers.base import TenantWorker, PollingWorker
from framework.batch.job_store import (
    get_pending_jobs,
    mark_processing,
    mark_completed,
    mark_failed,
    save_results,
)
from framework.llm.task_executor import execute_operation
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class BatchJobWorker(PollingWorker):
    """
    Worker that processes batch jobs for a tenant.
    
    Polls for pending batch jobs and processes them one at a time.
    Uses the TENANT environment variable to connect to the correct
    tenant database.
    
    Usage:
        # Set environment and run
        export TENANT=acme-corp
        python -m framework.workers.batch_worker
        
        # Or in code:
        worker = BatchJobWorker()
        await worker.start()
    """
    
    poll_interval: int = 10  # Check for new jobs every 10 seconds
    
    async def poll(self) -> None:
        """Check for and process pending batch jobs."""
        try:
            # Get pending jobs for this tenant
            pending_jobs = await get_pending_jobs(tenant_id=self.tenant)
            
            if not pending_jobs:
                logger.debug(f"No pending batch jobs for tenant '{self.tenant}'")
                return
            
            logger.info(
                f"Found {len(pending_jobs)} pending batch job(s) for tenant '{self.tenant}'"
            )
            
            # Process each job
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
        
        logger.info(f"Processing batch job {job_id} for tenant '{self.tenant}'")
        
        try:
            # Mark as processing
            await mark_processing(job_id)
            
            # Get the request payload
            request_payload = job.get("request_payload", {})
            
            # Import and validate request
            from app.endpoints.completions import CompletionRequest
            request = CompletionRequest.model_validate(request_payload)
            config = request.to_config()
            
            # Execute the operation
            results = await execute_operation(config, tenant_id=self.tenant)
            
            # Format results for storage
            formatted = [
                {
                    "index": record["index"],
                    "success": record["success"],
                    "result": record["result"],
                    "error": record["error"],
                }
                for record in results
            ]
            
            # Save results and mark complete
            await save_results(job_id, formatted)
            await mark_completed(job_id)
            
            logger.info(
                f"Batch job {job_id} completed successfully",
                extra={
                    "job_id": job_id,
                    "tenant": self.tenant,
                    "total_items": len(formatted),
                    "successful_items": sum(1 for r in formatted if r["success"]),
                }
            )
            
        except Exception as exc:
            logger.error(
                f"Batch job {job_id} failed: {exc}",
                exc_info=True,
                extra={
                    "job_id": job_id,
                    "tenant": self.tenant,
                    "error": str(exc),
                }
            )
            await mark_failed(job_id, str(exc))


class SingleBatchJobWorker(TenantWorker):
    """
    Worker that processes a single batch job and exits.
    
    Useful for ECS tasks where each task processes one job.
    Reads JOB_ID from environment in addition to TENANT.
    
    Usage:
        export TENANT=acme-corp
        export JOB_ID=job-12345
        python -m framework.workers.batch_worker --single
    """
    
    def __init__(self, tenant: Optional[str] = None, job_id: Optional[str] = None):
        """
        Initialize the worker.
        
        Args:
            tenant: Optional tenant name (defaults to TENANT env var)
            job_id: Optional job ID (defaults to JOB_ID env var)
        """
        super().__init__(tenant)
        self.job_id = job_id or os.environ.get("JOB_ID")
        if not self.job_id:
            raise ValueError(
                "No job ID provided. Set JOB_ID environment variable."
            )
    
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
    parser.add_argument(
        "--single",
        action="store_true",
        help="Process a single job (requires JOB_ID env var) and exit"
    )
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=None,
        help="Maximum number of poll iterations (default: run forever)"
    )
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=10,
        help="Seconds between poll iterations (default: 10)"
    )
    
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
