"""Resolve KB document references (document_id + source_file + s3_key) from the indexed chunk store."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

import sqlalchemy as sa

from agentflow_core.database.connection import tenant_session_scope
from agentflow_core.knowledge.kb_source_objects import KBSourceObjectIntegrityError
from agentflow_core.knowledge.source_text import validate_source_text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def lookup_kb_document_reference(
    *,
    kb_id: str,
    document_id: str | None,
    file_path: str | None,
    source_is_readable: Callable[[str, str], bool] | None = None,
    session: AsyncSession | None = None,
) -> dict[str, str] | None:
    """Resolve a KB document reference from indexed document metadata."""
    if not document_id:
        return None

    async with tenant_session_scope(session) as scoped:
        result = await scoped.execute(
            sa.text(
                """
                SELECT document_id,
                       MIN(source_file) AS source_file,
                       CASE
                           WHEN COUNT(DISTINCT s3_key)
                                + CASE WHEN BOOL_OR(s3_key IS NULL) THEN 1 ELSE 0 END = 1
                           THEN MIN(s3_key)
                           ELSE NULL
                       END AS s3_key,
                       MAX(NULLIF(chunk_metadata->>'source_type', '')) AS source_type,
                       MAX(NULLIF(chunk_metadata->>'media_type', '')) AS media_type,
                       MAX(NULLIF(chunk_metadata->>'content_type', '')) AS content_type,
                       MIN(NULLIF(chunk_metadata->>'file_name', '')) AS file_name,
                       COUNT(DISTINCT NULLIF(chunk_metadata->>'file_name', '')) AS file_name_variants,
                       BOOL_OR(chunk_metadata ? 'file_name'
                         AND jsonb_typeof(chunk_metadata->'file_name') NOT IN ('string', 'null')) AS invalid_file_name,
                       MAX((chunk_metadata->'kb_source_text')::text) AS source_text,
                       COUNT(DISTINCT chunk_metadata->'kb_source_text')
                         + CASE WHEN BOOL_OR(chunk_metadata->'kb_source_text' IS NULL) THEN 1 ELSE 0 END
                         AS source_text_variants,
                       BOOL_OR(chunk_metadata ? 'image_text') AS has_image_text,
                       COUNT(DISTINCT (s3_key, file_hash, kb_cache_fingerprint)) AS originals,
                       MIN(file_hash) AS original_sha256,
                       MIN(kb_cache_fingerprint) AS processing_fingerprint
                FROM kb_documents
                WHERE kb_id = :kb_id AND document_id = :document_id
                GROUP BY document_id
                ORDER BY MIN(chunk_index) ASC
                LIMIT 1
                """
            ),
            {"kb_id": kb_id, "document_id": document_id},
        )
        row = result.fetchone()

    if row is None:
        return None

    mapping = row._mapping
    source_file = str(mapping.get("source_file") or file_path or mapping["document_id"])
    s3_key = str(mapping.get("s3_key") or "")
    reference = {
        "document_id": str(mapping["document_id"]),
        "file_path": source_file,
        "source_file": source_file,
        "s3_key": s3_key,
    }
    if source_is_readable is not None and not source_is_readable(reference["document_id"], source_file):
        return None
    if mapping["invalid_file_name"] or mapping["file_name_variants"] > 1:
        raise KBSourceObjectIntegrityError(kb_id=kb_id, document_id=document_id, reason="invalid_metadata")
    if mapping["file_name"] is not None:
        reference["file_name"] = mapping["file_name"]
    if mapping["original_sha256"] is not None:
        if mapping["originals"] != 1:
            raise KBSourceObjectIntegrityError(kb_id=kb_id, document_id=document_id, reason="invalid_metadata")
        reference["original_sha256"] = mapping["original_sha256"]
    if mapping.get("source_text") is not None or mapping.get("has_image_text"):
        if mapping["source_text"] is None or mapping["source_text_variants"] != 1 or mapping["originals"] != 1:
            raise KBSourceObjectIntegrityError(kb_id=kb_id, document_id=document_id, reason="invalid_metadata")
        source_text = validate_source_text(
            mapping["source_text"],
            kb_id=kb_id,
            document_id=document_id,
            original_key=s3_key,
            original_sha256=mapping["original_sha256"],
            processing_fingerprint=mapping["processing_fingerprint"],
        )
        reference["source_text"] = source_text.model_dump_json()
    source_type = str(mapping.get("source_type") or "")
    if source_type:
        reference["source_type"] = source_type
    for metadata_key in ("media_type", "content_type"):
        metadata_value = str(mapping.get(metadata_key) or "")
        if metadata_value:
            reference[metadata_key] = metadata_value
    return reference
