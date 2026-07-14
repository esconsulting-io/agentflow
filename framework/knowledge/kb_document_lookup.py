"""Resolve KB document references (document_id + source_file + s3_key) from the indexed chunk store."""

from __future__ import annotations

import sqlalchemy as sa

from framework.database.connection import get_database

KB_DOCUMENT_VIEWER_MAX_CHUNKS = 1000
KB_DOCUMENT_VIEWER_MAX_CHUNK_CHARS = 20_000
KB_DOCUMENT_VIEWER_MAX_CONTENT_CHARS = 5_000_000


class KBDocumentReconstructionLimitError(ValueError):
    """Raised when a document exceeds the bounded viewer reconstruction size."""


async def lookup_kb_document_reference(
    *,
    kb_id: str,
    document_id: str | None,
    file_path: str | None,
) -> dict[str, str] | None:
    """Resolve a KB document reference from indexed document metadata."""
    if not document_id:
        return None

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT document_id, source_file, s3_key,
                       MAX(NULLIF(chunk_metadata->>'source_type', '')) AS source_type,
                       MAX(NULLIF(chunk_metadata->>'media_type', '')) AS media_type,
                       MAX(NULLIF(chunk_metadata->>'content_type', '')) AS content_type
                FROM kb_documents
                WHERE kb_id = :kb_id AND document_id = :document_id
                GROUP BY document_id, source_file, s3_key
                ORDER BY MIN(chunk_index) ASC, source_file ASC, s3_key ASC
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
    source_type = str(mapping.get("source_type") or "")
    if source_type:
        reference["source_type"] = source_type
    for metadata_key in ("media_type", "content_type"):
        metadata_value = str(mapping.get(metadata_key) or "")
        if metadata_value:
            reference[metadata_key] = metadata_value
    return reference


async def reconstruct_kb_document_content(*, kb_id: str, document_id: str) -> dict[str, str] | None:
    """Reconstruct one indexed document in deterministic, bounded chunk order.

    This is deliberately scoped by both tenant-resolved ``kb_id`` and the exact
    ``document_id``. It is the fallback for URL-backed documents whose extracted
    source has no S3 object; it never scans unrelated KB documents.
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT document_id, source_file, s3_key,
                       LEFT(content, :max_chunk_chars) AS content,
                       chunk_index, id
                FROM kb_documents
                WHERE kb_id = :kb_id AND document_id = :document_id
                ORDER BY chunk_index ASC, id ASC
                LIMIT :max_chunks
                """
            ),
            {
                "kb_id": kb_id,
                "document_id": document_id,
                "max_chunks": KB_DOCUMENT_VIEWER_MAX_CHUNKS + 1,
                "max_chunk_chars": KB_DOCUMENT_VIEWER_MAX_CHUNK_CHARS + 1,
            },
        )
        rows = result.mappings().all()

    if not rows:
        return None
    if len(rows) > KB_DOCUMENT_VIEWER_MAX_CHUNKS:
        raise KBDocumentReconstructionLimitError("Document exceeds the viewer chunk limit")

    content_parts: list[str] = []
    for row in rows:
        content = str(row["content"] or "")
        if len(content) > KB_DOCUMENT_VIEWER_MAX_CHUNK_CHARS:
            raise KBDocumentReconstructionLimitError("Document chunk exceeds the viewer size limit")
        content_parts.append(content)

    content_text = "\n\n".join(content_parts)
    if len(content_text) > KB_DOCUMENT_VIEWER_MAX_CONTENT_CHARS:
        raise KBDocumentReconstructionLimitError("Document exceeds the viewer content limit")

    return {
        "document_id": str(rows[0]["document_id"]),
        "file_path": str(rows[0]["source_file"] or rows[0]["document_id"]),
        "s3_key": str(rows[0]["s3_key"] or ""),
        "content": content_text,
    }
