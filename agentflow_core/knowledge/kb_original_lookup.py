"""Resolve retained originals independently of searchable chunks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import sqlalchemy as sa

from agentflow_core.database.connection import tenant_session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class KBOriginalReference:
    document_id: str
    source_file: str
    object_key: str | None
    original_filename: str | None
    media_type: str | None
    source_type: str | None
    size_bytes: int | None
    checksum_sha256: str | None
    indexed_filename: str | None
    legacy: bool


async def lookup_kb_original_reference(
    *, kb_id: str, document_id: str, session: AsyncSession | None = None
) -> KBOriginalReference | None:
    """Custody owns a managed KB, including tombstones; only wholly untracked KBs use legacy metadata."""
    async with tenant_session_scope(session) as scoped:
        row = (
            (
                await scoped.execute(
                    sa.text(
                        """
                    WITH custody AS MATERIALIZED (
                        SELECT EXISTS (SELECT 1 FROM kb_source_files WHERE kb_id = :kb_id) AS managed
                    ), original AS (
                        SELECT document_id, source_file, object_key, original_filename, media_type,
                               'file'::text AS source_type, size_bytes, checksum_sha256,
                               NULL::text AS indexed_filename, false AS legacy
                        FROM kb_source_files WHERE kb_id = :kb_id AND document_id = :document_id AND state <> 'removed'
                        UNION ALL
                        SELECT document_id, MIN(source_file),
                               CASE WHEN COUNT(DISTINCT s3_key)
                                    + CASE WHEN BOOL_OR(s3_key IS NULL) THEN 1 ELSE 0 END = 1
                                    THEN MIN(s3_key) END,
                               MAX(NULLIF(chunk_metadata->>'original_filename', '')),
                               COALESCE(MAX(NULLIF(chunk_metadata->>'media_type', '')),
                                        MAX(NULLIF(chunk_metadata->>'content_type', ''))),
                               MAX(NULLIF(chunk_metadata->>'source_type', '')),
                               NULL::bigint, NULL::text,
                               MAX(NULLIF(chunk_metadata->>'filename', '')), true
                        FROM kb_documents
                        WHERE kb_id = :kb_id AND document_id = :document_id AND NOT (SELECT managed FROM custody)
                        GROUP BY document_id
                    ) SELECT * FROM original
                    """
                    ),
                    {"kb_id": kb_id, "document_id": document_id},
                )
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        return None
    source_file = row["source_file"]
    return KBOriginalReference(
        document_id=row["document_id"],
        source_file=source_file,
        object_key=row["object_key"],
        original_filename=row["original_filename"],
        media_type=row["media_type"],
        source_type=row["source_type"],
        size_bytes=row["size_bytes"],
        checksum_sha256=row["checksum_sha256"],
        indexed_filename=row["indexed_filename"],
        legacy=row["legacy"],
    )
