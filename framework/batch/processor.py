"""
Batch job processor.

Handles background processing of batch jobs submitted via the API.
"""
from __future__ import annotations
from typing import Any, TYPE_CHECKING
from framework.batch.job_store import mark_processing, mark_completed, mark_failed, save_results
from framework.llm.task_executor import execute_operation
from framework.logging.enhanced_logger import get_logger

if TYPE_CHECKING:
    from app.endpoints.completions import CompletionRequest

logger = get_logger()


async def process_batch_job(
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str | None,
) -> None:
    """
    Process a batch job in the background.
    
    Args:
        job_id: Unique job identifier
        request_payload: Serialized CompletionRequest
        tenant_id: Tenant identifier for multi-tenancy
    """
    # Import inside function to avoid circular import
    from app.endpoints.completions import CompletionRequest
    request = CompletionRequest.model_validate(request_payload)
    config = request.to_config()

    await mark_processing(job_id)
    
    try:
        results = await execute_operation(config, tenant_id=tenant_id)
        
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
        
        await save_results(job_id, formatted)
        await mark_completed(job_id)
        
        logger.info(f"Batch job {job_id} completed successfully", extra={
            "job_id": job_id,
            "tenant_id": tenant_id,
            "total_items": len(formatted),
            "successful_items": sum(1 for r in formatted if r["success"]),
        })
        
    except Exception as exc:
        logger.error(f"Batch job {job_id} failed: {exc}", exc_info=True, extra={
            "job_id": job_id,
            "tenant_id": tenant_id,
            "error": str(exc),
        })
        await mark_failed(job_id, str(exc))


__all__ = ["process_batch_job"]

