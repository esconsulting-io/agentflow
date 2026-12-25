"""Re-embed archival memories with the tenant's current memory embedding model, as a batch-worker job.

Semantic recall and sleep-time consolidation match only rows embedded by the current model, so after the tenant's
embedding model changes, older archival rows are reachable by keyword alone until their vectors are rewritten.
Changing the tenant's embedding model queues this job in the same transaction, and tenant bootstrap queues it whenever
a row is not embedded with the current model (rows written before embeddings carried their model, or a deployment
that changed the default model). A queued job is reused, so repeated triggers before it starts collapse into one run;
a trigger while a job runs queues another using the newer model. Every bulk write is fenced by the selected tenant
model; a superseded job stops without changing newer vectors. The job is idempotent and safe to requeue after a
lost lease.
"""

from __future__ import annotations

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.batch.job_store import (
    mark_completed,
    mark_failed,
    mark_processing,
    run_with_processing_lease,
    save_results,
)
from agentflow_core.context.tool_context import service_principal_context
from agentflow_core.database.base import MemoryEmbeddingModelChanged
from agentflow_core.database.connection import get_database
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.memory.embedding import embed_memory_contents, resolve_memory_embedding_model
from agentflow_core.memory.reembed_queue import enqueue_memory_reembed_in_session
from agentflow_core.memory.store import MemoryStore
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.db_session import write_scope

logger = get_logger()

MEMORY_REEMBED_TIMEOUT_SECONDS = 3600


async def queue_memory_reembed_if_needed(tenant_id: str, *, session: AsyncSession | None = None) -> bool:
    """Queue a re-embed job when any archival row is not embedded with the current model; return whether it did.

    A tenant with no enabled embedding model has no model to re-embed with, so nothing is queued.
    """
    try:
        embedding_model = await resolve_memory_embedding_model(tenant_id)
    except TenantModelPolicyError as e:
        logger.info(
            "Memory re-embed not queued: the tenant has no memory embedding model",
            event="memory_reembed.no_embedding_model",
            data={"tenant_id": tenant_id, "reason": redact_text(str(e))},
        )
        return False
    store = MemoryStore(await get_database())
    if not await store.has_archival_memories_to_embed(embedding_model):
        return False
    async with write_scope(store.db, session) as scoped:
        await enqueue_memory_reembed_in_session(scoped, tenant_id=tenant_id)
    return True


async def reembed_archival_memories(tenant_id: str) -> dict[str, int | str]:
    """Embed every archival row whose vector is missing or from another model, one provider request per page."""
    store = MemoryStore(await get_database())
    embedding_model = await resolve_memory_embedding_model(tenant_id)
    rows_read = 0
    rows_embedded = 0
    after_id: str | None = None
    while page := await store.list_archival_memories_to_embed(embedding_model, after_id=after_id):
        vectors = await embed_memory_contents([content for _id, content in page], model=embedding_model)
        try:
            rows_embedded += await store.store_archival_memory_embeddings(
                [(memory_id, content, vector) for (memory_id, content), vector in zip(page, vectors, strict=True)],
                embedding_model=embedding_model,
            )
        except MemoryEmbeddingModelChanged:
            logger.info(
                "Stopped superseded memory re-embedding job",
                event="memory_reembed.superseded",
                data={"tenant_id": tenant_id, "embedding_model": embedding_model},
            )
            return {
                "status": "superseded",
                "embedding_model": embedding_model,
                "rows_read": rows_read + len(page),
                "rows_embedded": rows_embedded,
            }
        rows_read += len(page)
        after_id = page[-1][0]
    if await store.has_archival_memories_to_embed(embedding_model):
        raise RuntimeError(f"archival memories still need embedding with {embedding_model}")
    return {"embedding_model": embedding_model, "rows_read": rows_read, "rows_embedded": rows_embedded}


async def process_memory_reembed_job(*, job_id: str, tenant_id: str) -> None:
    """Claim and run one queued re-embed job with a renewable lease."""
    ownership = await mark_processing(job_id)
    if ownership is None:
        logger.info(
            "Skipping memory re-embed because the job is no longer queued",
            event="memory_reembed.job_not_queued",
            data={"job_id": job_id, "tenant_id": tenant_id},
        )
        return
    try:
        with service_principal_context(tenant_id):
            stats = await asyncio.wait_for(
                run_with_processing_lease(reembed_archival_memories(tenant_id), ownership),
                timeout=MEMORY_REEMBED_TIMEOUT_SECONDS,
            )
        await save_results(ownership, [{"index": 0, "success": True, "result": stats, "error": None}])
        await mark_completed(ownership)
        logger.info(
            "Memory re-embed job completed",
            event="memory_reembed.completed",
            data={"job_id": job_id, "tenant_id": tenant_id, **stats},
        )
    except BatchJobClaimLost:
        return
    except TimeoutError:
        await mark_failed(ownership, f"Memory re-embed timed out after {MEMORY_REEMBED_TIMEOUT_SECONDS}s")
        logger.error(
            "Memory re-embed job timed out",
            event="memory_reembed.timeout",
            data={"job_id": job_id, "tenant_id": tenant_id, "timeout_seconds": MEMORY_REEMBED_TIMEOUT_SECONDS},
        )
    except Exception as exc:  # noqa: BLE001 - every failure is recorded on the job and logged for operators
        await mark_failed(ownership, redact_text(str(exc)))
        logger.error(
            "Memory re-embed job failed",
            event="memory_reembed.failed",
            data={"job_id": job_id, "tenant_id": tenant_id, "error_type": type(exc).__name__},
            exc_info=exc,
        )
