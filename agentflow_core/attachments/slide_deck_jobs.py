"""Prepare uploaded PowerPoints on the existing durable background queue."""

from agentflow_core.attachments.ingestion import get_attachment_metadata
from agentflow_core.batch.job_store import (
    mark_completed,
    mark_failed,
    mark_processing,
    run_with_processing_lease,
)
from agentflow_core.knowledge.sources.slide_deck import prepare_slide_deck
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text

logger = get_logger()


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
