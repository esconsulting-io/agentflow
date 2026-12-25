"""Shared reads of the tenant ``kb_documents`` chunk table over a borrowed asyncpg connection."""

from collections.abc import Mapping
from typing import Any

import asyncpg

from agentflow_core.knowledge.file_access import managed_file_read_predicate

CHUNK_IDENTITY_COLUMNS = ("document_id", "chunk_index", "source_file", "s3_key")


def chunk_metadata(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return a chunk row's metadata with its identity columns as the only source of those keys.

    ``row`` must select ``chunk_metadata`` and every column in ``CHUNK_IDENTITY_COLUMNS``. A chunk
    without an original object (``s3_key`` NULL) carries no ``s3_key`` key.
    """
    stored = row["chunk_metadata"]
    metadata: dict[str, Any] = {} if stored is None else dict(stored)
    for column in CHUNK_IDENTITY_COLUMNS:
        metadata.pop(column, None)
        if row[column] is not None:
            metadata[column] = row[column]
    return metadata


async def sample_chunk_metadata(
    conn: asyncpg.Connection,
    *,
    kb_ids: list[str],
    denied_resource_ids: list[str],
    sample_size: int,
) -> dict[str, list[dict[str, Any]]]:
    """Return up to ``sample_size`` readable chunks' metadata per KB, in chunk-id order, in one query.

    A KB without readable chunks maps to an empty list.
    """
    rows = await conn.fetch(
        "SELECT k.kb_id::text AS kb_id, d.chunk_metadata, d.document_id, d.chunk_index, d.source_file, d.s3_key "  # noqa: S608  # QRY-5[sql-builder]: managed_file_read_predicate with a literal placeholder
        "FROM unnest($1::uuid[]) AS k(kb_id) CROSS JOIN LATERAL ("
        "SELECT id, chunk_metadata, document_id, chunk_index, source_file, s3_key FROM kb_documents "
        f"WHERE kb_id = k.kb_id AND {managed_file_read_predicate('$2::text[]')} "
        "ORDER BY id LIMIT $3) AS d ORDER BY k.kb_id, d.id",
        kb_ids,
        sorted(set(denied_resource_ids)),
        sample_size,
    )
    samples: dict[str, list[dict[str, Any]]] = {kb_id: [] for kb_id in kb_ids}
    for row in rows:
        samples[row["kb_id"]].append(chunk_metadata(row))
    return samples
