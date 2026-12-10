"""Prepare uploaded PowerPoints on the existing durable background queue."""

from framework.attachments.ingestion import get_attachment_metadata
from framework.batch.job_store import (
    JobMetadata,
    create_job,
    mark_completed,
    mark_failed,
    mark_processing,
    run_with_processing_lease,
)
from framework.database.connection import tenant_context
from framework.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from framework.knowledge.sources.slide_deck import prepare_slide_deck
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text

logger = get_logger()

OPERATION = "slide_deck_prepare"


async def enqueue_slide_deck(file_id: str, *, tenant: str, user_id: str | None) -> None:
    async with tenant_context(tenant):
        # Upload jobs are keyed by file, independently of any conversation or tool call.
        await create_job(
            f"{OPERATION}_{file_id}",
            user_id,
            [],
            JobMetadata(
                operation=OPERATION,
                idempotency_key=f"{OPERATION}:{file_id}",
                config={"file_id": file_id},
                runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
            ),
        )


async def process_slide_deck_job(*, job_id: str, request_payload: dict, tenant_id: str) -> None:
    ownership = await mark_processing(job_id)
    if ownership is None:
        return
    try:
        metadata = await get_attachment_metadata(request_payload["file_id"], tenant=tenant_id)
        # Deleted sources must never be resurrected from queue payloads.
        if metadata is not None:
            if metadata["file_type"] != ".pptx" or not metadata.get("s3_key"):
                raise ValueError("Slide job requires a stored PowerPoint original")
            await run_with_processing_lease(
                prepare_slide_deck(tenant_id, metadata["s3_key"], metadata["content_hash"]), ownership
            )
        await mark_completed(ownership)
    except Exception as exc:  # noqa: BLE001 - failed background work must be durably observable
        logger.warning(
            "Slide deck job failed",
            event="slide_deck_job.failed",
            data={"job_id": job_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        await mark_failed(ownership, redact_text(str(exc), max_chars=512))
