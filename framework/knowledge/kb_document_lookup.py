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

    from framework.evals.knowledge import knowledge_document_table

    table_name = await knowledge_document_table(kb_id)

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                f"""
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
                       MAX(NULLIF(chunk_metadata->>'content_type', '')) AS content_type
                FROM {table_name}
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
    source_type = str(mapping.get("source_type") or "")
    if source_type:
        reference["source_type"] = source_type
    for metadata_key in ("media_type", "content_type"):
        metadata_value = str(mapping.get(metadata_key) or "")
        if metadata_value:
            reference[metadata_key] = metadata_value
    return reference
