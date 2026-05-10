"""Resolve KB document references (document_id + source_file + s3_key) from the indexed chunk store."""

from __future__ import annotations

import sqlalchemy as sa

from framework.database.connection import get_database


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
                SELECT document_id, source_file, s3_key
                FROM kb_documents
                WHERE kb_id = :kb_id AND document_id = :document_id
                ORDER BY chunk_index ASC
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
    return {
        "document_id": str(mapping["document_id"]),
        "file_path": source_file,
        "s3_key": s3_key,
    }
