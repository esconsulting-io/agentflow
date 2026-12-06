"""Persisted KB source/index facts shared by catalog, detail and attachment views."""

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession


async def read_catalog_rows(
    session: AsyncSession, *, where_clause: str, params: dict[str, object], include_stats: bool = False
) -> list[RowMapping]:
    """Read persisted source/index facts after the caller's authorized page boundary."""
    params = {**params, "include_stats": include_stats}
    result = await session.execute(
        # ``where_clause`` is assembled only from fixed SQL fragments at authorized call sites;
        # user search text is bound through ``:search``.
        # codeql[py/sql-injection]
        text(
            f"""
            WITH catalog AS MATERIALIZED (
                SELECT k.id, k.name, k.description, k.config, k.is_public, k.created_by_user_id,
                       k.created_at, k.updated_at, k.enrichment_completed_at, k.available,
                       k.source_index_empty, k.owner_provider, k.owner_scope_type, k.owner_scope_id,
                       k.extra_metadata->>'managed_by' AS managed_by
                FROM knowledge_bases k
                {where_clause}
                ORDER BY k.created_at DESC, k.id DESC
                LIMIT :limit OFFSET :offset
            )
            SELECT
                k.id::text AS id,
                k.name,
                k.description,
                k.config,
                k.is_public,
                k.created_by_user_id,
                k.created_at,
                k.updated_at,
                k.enrichment_completed_at,
                k.available,
                k.source_index_empty,
                k.owner_provider,
                k.owner_scope_type,
                k.owner_scope_id,
                k.managed_by,
                indexed.chunk_count,
                indexed.document_count,
                indexed.total_characters, indexed.total_words, indexed.average_chunk_size,
                originals.inventory_managed AS has_source_inventory,
                originals.visible_processing_status,
                originals.empty_source_names,
                CASE WHEN originals.inventory_managed THEN originals.source_count
                     ELSE indexed.document_count END AS file_count
            FROM catalog k
            LEFT JOIN LATERAL (
                SELECT EXISTS (SELECT 1 FROM kb_source_files WHERE kb_id = k.id) AS inventory_managed,
                       COUNT(*) AS source_count,
                       CASE WHEN COUNT(*) = 0 THEN NULL
                            WHEN BOOL_OR(s.state = 'processing') THEN 'processing'
                            WHEN BOOL_OR(s.state IN ('uploaded', 'queued')) THEN 'queued'
                            WHEN BOOL_OR(s.state = 'failed') THEN 'failed'
                            ELSE 'ready' END AS visible_processing_status,
                       COALESCE(
                           array_agg(s.display_name ORDER BY s.display_name)
                               FILTER (WHERE :include_stats AND s.state = 'empty'),
                           ARRAY[]::text[]
                       ) AS empty_source_names
                FROM (
                    SELECT s.state,
                           COALESCE(s.original_filename, regexp_replace(s.source_file, '^.*/', '')) AS display_name
                    FROM kb_source_files s
                    WHERE s.kb_id = k.id AND s.state <> 'removed'
                      AND NOT (s.document_id = ANY(CAST(:denied_files AS text[])))
                      AND NOT (k.id::text || '/' || s.document_id = ANY(CAST(:denied_files AS text[])))
                      AND NOT (s.source_file = ANY(CAST(:denied_files AS text[])))
                      AND (s.original_filename IS NULL
                           OR NOT (s.original_filename = ANY(CAST(:denied_files AS text[]))))
                ) s
            ) originals ON true
            LEFT JOIN LATERAL (
                SELECT COUNT(*) AS chunk_count, COUNT(DISTINCT d.document_id) AS document_count,
                           COALESCE(SUM(CASE WHEN :include_stats THEN length(d.content) ELSE 0 END), 0)
                               AS total_characters,
                           COALESCE(SUM(CASE WHEN :include_stats AND d.content ~ '[^[:space:]]'
                               THEN cardinality(regexp_split_to_array(
                                   regexp_replace(d.content, '^[[:space:]]+|[[:space:]]+$', '', 'g'),
                                   '[[:space:]]+')) ELSE 0 END), 0)
                               AS total_words,
                           COALESCE(AVG(CASE WHEN :include_stats THEN length(d.content) END), 0)
                               AS average_chunk_size
                FROM kb_documents d
                LEFT JOIN kb_source_files s ON s.kb_id = d.kb_id AND s.document_id = d.document_id
                WHERE d.kb_id = k.id
                  AND (NOT originals.inventory_managed OR (s.document_id IS NOT NULL AND s.state <> 'removed'))
                  AND NOT (d.document_id = ANY(CAST(:denied_files AS text[])))
                  AND NOT (k.id::text || '/' || d.document_id = ANY(CAST(:denied_files AS text[])))
                  AND NOT (d.source_file = ANY(CAST(:denied_files AS text[])))
                  AND (s.original_filename IS NULL
                       OR NOT (s.original_filename = ANY(CAST(:denied_files AS text[]))))
                  AND (d.chunk_metadata->>'filename' IS NULL
                       OR NOT (d.chunk_metadata->>'filename' = ANY(CAST(:denied_files AS text[]))))
                  AND (originals.inventory_managed
                       OR NOT (regexp_replace(d.source_file, '^.*/', '') = ANY(CAST(:denied_files AS text[]))))
            ) indexed ON true
            ORDER BY k.created_at DESC, k.id DESC
            """  # noqa: S608  # QRY-5: where_clause is fixed SQL built at authorized call sites; values are bound
        ),
        params,
    )
    return list(result.mappings().all())
