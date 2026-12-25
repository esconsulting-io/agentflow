"""Knowledge-base catalog reads for the KB endpoints: catalog pages, readable selections and name checks.

``access_sql`` arguments are fixed SQL fragments from the endpoints' shared catalog-access builder
(``app/endpoints/knowledge_bases/catalog_access.py``); every value they reference is bound through ``access_params``.
"""

from typing import Any
import uuid

import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.engine import Row, RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.connection import tenant_session_scope
from agentflow_core.database.migration_models import (
    KnowledgeBaseDeletion,
    KnowledgeBaseModel,
    KnowledgeBaseStorageWrite,
)
from agentflow_core.plugins.contracts import ScopeRef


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
                LIMIT :limit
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
                indexed.total_characters, indexed.total_words, indexed.average_chunk_size, indexed.pdf_images_skipped,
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
                               AS average_chunk_size,
                           COALESCE(BOOL_OR(d.chunk_metadata->'pdf_images_skipped' = 'true'::jsonb)
                               FILTER (WHERE :include_stats), false) AS pdf_images_skipped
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
            """  # noqa: S608  # QRY-5[sql-builder]: where_clause is fixed SQL built at authorized call sites; values are bound
        ),
        params,
    )
    return list(result.mappings().all())


async def readable_active_kb_ids(
    session: AsyncSession, kb_ids: list[str], *, access_sql: str, access_params: dict[str, object]
) -> set[str]:
    """The ids among ``kb_ids`` of active, available KBs the access fragment lets the caller read."""
    # codeql[py/sql-injection]
    result = await session.execute(
        text(f"""
            SELECT k.id::text AS kb_id FROM knowledge_bases k
            WHERE k.id::text = ANY(CAST(:kb_ids AS text[]))
              AND k.published_at IS NOT NULL AND k.archived_at IS NULL AND k.available = true {access_sql}
        """),  # noqa: S608  # QRY-5[sql-builder]: access/where fragments are fixed SQL from catalog_access; values are bound
        {**access_params, "kb_ids": kb_ids},
    )
    return set(result.scalars())


async def readable_kb_records(
    session: AsyncSession,
    kb_ids: list[str],
    *,
    availability_sql: str,
    access_sql: str,
    access_params: dict[str, object],
) -> list[KnowledgeBaseModel]:
    """The active KB rows among ``kb_ids`` that the availability and access fragments admit, ordered by id."""
    # codeql[py/sql-injection]
    statement = sa.select(KnowledgeBaseModel).from_statement(
        sa.text(f"""
        SELECT k.* FROM knowledge_bases k
        WHERE k.id::text = ANY(CAST(:kb_ids AS text[]))
          AND k.published_at IS NOT NULL AND k.archived_at IS NULL {availability_sql} {access_sql}
        ORDER BY k.id
        """)  # noqa: S608  # QRY-5[sql-builder]: access/where fragments are fixed SQL from catalog_access; values are bound
    )
    return list((await session.execute(statement, {**access_params, "kb_ids": kb_ids})).scalars())


async def active_kb_scope_rows(session: AsyncSession, kb_ids: list[str]) -> list[Row[Any]]:
    """Id, name, availability, visibility, creator and owner-scope columns of the active KBs among ``kb_ids``."""
    result = await session.execute(
        sa.select(
            KnowledgeBaseModel.id,
            KnowledgeBaseModel.name,
            KnowledgeBaseModel.available,
            KnowledgeBaseModel.is_public,
            KnowledgeBaseModel.created_by_user_id,
            KnowledgeBaseModel.owner_provider,
            KnowledgeBaseModel.owner_scope_type,
            KnowledgeBaseModel.owner_scope_id,
        ).where(
            KnowledgeBaseModel.id.in_([uuid.UUID(kb_id) for kb_id in kb_ids]),
            KnowledgeBaseModel.live(),
        )
    )
    return list(result.all())


async def knowledge_base_name_exists(
    name: str, *, owner_scope: ScopeRef | None, session: AsyncSession | None = None
) -> bool:
    """Return whether an active KB already uses ``name`` within ``owner_scope`` (``None``: tenant-wide KBs).

    Joins ``session`` when the caller holds one; otherwise reads through its own tenant session.
    """
    if owner_scope is None:
        owner_match = sa.and_(
            KnowledgeBaseModel.owner_provider.is_(None),
            KnowledgeBaseModel.owner_scope_type.is_(None),
            KnowledgeBaseModel.owner_scope_id.is_(None),
        )
    else:
        owner_match = sa.and_(
            KnowledgeBaseModel.owner_provider == owner_scope.provider,
            KnowledgeBaseModel.owner_scope_type == owner_scope.scope_type,
            KnowledgeBaseModel.owner_scope_id == owner_scope.scope_id,
        )
    async with tenant_session_scope(session) as read_session:
        exists = await read_session.scalar(
            sa.select(
                sa.exists().where(
                    KnowledgeBaseModel.name == name,
                    KnowledgeBaseModel.live(),
                    owner_match,
                )
            )
        )
    return bool(exists)


async def get_kb_deletion(session: AsyncSession, deletion_id: uuid.UUID) -> KnowledgeBaseDeletion | None:
    """The deletion receipt by id, or None."""
    return await session.get(KnowledgeBaseDeletion, deletion_id)


async def count_kb_storage_writes(session: AsyncSession, kb_id: object) -> int:
    """How many object-store write intents are still recorded for ``kb_id``."""
    return (
        await session.execute(
            sa.select(sa.func.count())
            .select_from(KnowledgeBaseStorageWrite)
            .where(KnowledgeBaseStorageWrite.kb_id == kb_id)
        )
    ).scalar_one()
