"""Per-page and per-item steps of a KB ingest batch job."""

from __future__ import annotations

import json
from typing import Any
import uuid

from agentflow_core.batch.job_store import PendingJobItem, run_with_processing_lease
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost, BatchJobOwnership
from agentflow_core.domain_errors import SourceGenerationConflict
from agentflow_core.knowledge.kb_persistence import build_kb_cache_fingerprint
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.source_files import (
    SourceFileRecord,
    SourceIngestItem,
    SourceProcessingFailure,
    begin_source_processing,
    fail_source_processing,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text

logger = get_logger()


async def _begin_kb_source_records(
    kb: KnowledgeBase, pending_items: list[PendingJobItem], ownership: BatchJobOwnership
) -> dict[int, SourceFileRecord]:
    """Claim a page of versioned source items before any download; legacy ``s3_key`` pages claim nothing."""
    source_records: dict[int, SourceFileRecord] = {}
    if any("source_version" in item.data for item in pending_items):
        admitted_items = [SourceIngestItem.model_validate_json(json.dumps(item.data)) for item in pending_items]
        versions = [item.source_version for item in admitted_items]
        try:
            records = await begin_source_processing(
                kb_id=uuid.UUID(kb.id),
                versions=versions,
                processing_fingerprint=build_kb_cache_fingerprint(kb),
                job_ownership=ownership,
            )
        except SourceGenerationConflict as exc:
            await fail_source_processing(
                kb_id=uuid.UUID(kb.id),
                job_ownership=ownership,
                failures=[
                    SourceProcessingFailure(
                        document_id=version.document_id,
                        generation=version.generation,
                        error_message=f"File processing could not start: {redact_text(str(exc))}"[:1000],
                    )
                    for version in versions
                ],
            )
            raise
        source_records = {item.index: record for item, record in zip(pending_items, records, strict=True)}
    return source_records


async def _ingest_kb_source(
    kb: KnowledgeBase,
    idx: int,
    s3_key: Any,
    *,
    source_records: dict[int, SourceFileRecord],
    ownership: BatchJobOwnership,
) -> tuple[dict[str, Any], SourceProcessingFailure | None]:
    """Ingest one item; returns its result record and, for a failed versioned source, its failure."""
    try:
        if not isinstance(s3_key, str) or not s3_key.strip():
            raise ValueError("Missing s3_key for KB ingest item")
        if idx in source_records:
            result = await run_with_processing_lease(
                kb.process_file_incrementally(
                    s3_key=s3_key,
                    force_reprocess=True,
                    source_record=source_records[idx],
                    job_ownership=ownership,
                ),
                ownership,
            )
        else:
            result = await kb.add_content(s3_key=s3_key, force_reprocess=True)
        return {"index": idx, "success": True, "result": result, "error": None}, None
    except BatchJobClaimLost:
        raise
    except Exception as e:
        safe_error = f"File processing failed: {redact_text(str(e))}"[:1000]
        logger.error(f"KB ingest failed for {s3_key}: {safe_error}", exc_info=True, event="kb_ingest.source_failed")
        record = {"index": idx, "success": False, "result": None, "error": safe_error}
        if idx in source_records:
            source = source_records[idx]
            return record, SourceProcessingFailure(
                document_id=source.document_id,
                generation=source.generation,
                error_message=safe_error,
            )
        return record, None
