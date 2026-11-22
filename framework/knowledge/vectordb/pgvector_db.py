"""
PostgreSQL + pgvector chunk store for one knowledge base.

Semantic search runs filtered HNSW probes on the tenant's shared ``kb_documents``
table, keyword search runs PostgreSQL full-text search, and hybrid search fuses
both with Reciprocal Rank Fusion.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import json
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import urlparse
import uuid

import asyncpg

from config.settings import settings
from framework.database.connection import resolved_tenant_name, tenant_asyncpg_connection
from framework.knowledge.base import Document
from framework.knowledge.exceptions import IndexingError, VectorDBError
from framework.knowledge.file_access import managed_file_read_predicate
from framework.knowledge.kb_config import KB_VECTOR_FIELDS
from framework.knowledge.kb_source_objects import validate_kb_source_object_key
from framework.knowledge.metadata_filters import compile_metadata_filters
from framework.knowledge.mixins.result_fusion import ReciprocalRankFusion
from framework.knowledge.mixins.scoring import apply_freshness_boost
from framework.knowledge.source_files import SourceGenerationConflict, SourceRemoval, SourceVersion
from framework.knowledge.vectordb.reads import CHUNK_IDENTITY_COLUMNS, chunk_metadata
from framework.llm.embedding_dimensions import EmbeddingDimensionError, pad_to_storage_dimension
from framework.logging.enhanced_logger import get_logger

if TYPE_CHECKING:
    from framework.batch.job_store import BatchJobOwnership

logger = get_logger()

MISSING_CACHE_FINGERPRINT = "__missing_kb_cache_fingerprint__"

IndexStatePublisher = Callable[[asyncpg.Connection], Awaitable[None]]


@dataclass(frozen=True)
class DocumentChunkBatch:
    """All data required to write one source document's chunks."""

    document_id: str
    chunks: list[Document]
    embeddings: list[list[float]]
    file_hash: str
    source_file: str
    s3_key: str
    title_embeddings: list[list[float] | None] | None = None
    additional_field_embeddings: dict[str, list[list[float] | None]] | None = None
    source_version: SourceVersion | None = None


@dataclass(frozen=True)
class _PreparedDocumentChunkBatch:
    document_id: str
    records: list[tuple]
    native_dimension: int
    source_version: SourceVersion | None
    source_file: str
    s3_key: str
    file_hash: str


# Oldest pgvector release with ``hnsw.iterative_scan``. Without it a filtered
# HNSW probe stops after ``ef_search`` neighbours from every KB in the shared
# table, so a small KB gets only the few of them that are its own rows.
_MIN_PGVECTOR_VERSION = (0, 8, 0)
_iterative_scan_verified_tenants: set[str | None] = set()


def _parse_command_tag_count(result: str | None, command: str) -> int:
    """Parse the row-count suffix off an asyncpg command-tag (e.g. ``DELETE 5``).

    Returns 0 if ``result`` doesn't start with the expected command or is
    empty.
    """
    if result and result.startswith(command):
        return int(result.split()[-1])
    return 0


def _vec_to_literal(vec: list[float] | Any) -> str:
    """Convert an embedding vector to a pgvector-compatible string literal."""
    return "[" + ", ".join(str(float(x)) for x in vec) + "]"


async def _require_iterative_index_scan(conn: asyncpg.Connection) -> None:
    """Raise unless this tenant database's pgvector extension supports iterative HNSW scans (0.8.0+).

    A tenant is checked once per process; the extension version changes only through migrations.
    """
    tenant = resolved_tenant_name()
    if tenant in _iterative_scan_verified_tenants:
        return
    installed = await conn.fetchval("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
    if installed is None:
        raise VectorDBError(
            message="The pgvector extension is not installed in this database",
            db_type="pgvector",
            operation="connect",
            retryable=False,
        )
    if tuple(int(part) for part in installed.split(".")) < _MIN_PGVECTOR_VERSION:
        required = ".".join(str(part) for part in _MIN_PGVECTOR_VERSION)
        raise VectorDBError(
            message=(
                f"pgvector {installed} is installed; knowledge-base search needs {required} or newer for "
                "hnsw.iterative_scan. Run the database migrations, which update the extension."
            ),
            db_type="pgvector",
            operation="connect",
            details={"installed_version": installed, "required_version": required},
            retryable=False,
        )
    _iterative_scan_verified_tenants.add(tenant)


def _canonical_document_uuid_source(source_file: str | None, document_id: str) -> str:
    canonical_source = source_file or document_id
    parsed = urlparse(canonical_source)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return canonical_source
    return document_id


def _document_uuid_for_source(
    *,
    kb_id: str,
    source_file: str | None,
    document_id: str,
    chunks: list[Document],
) -> str:
    if chunks:
        metadata = chunks[0].metadata or {}
        if "document_uuid" in metadata:
            document_uuid = metadata["document_uuid"]
            if not isinstance(document_uuid, str) or not document_uuid or document_uuid != document_uuid.strip():
                raise ValueError("document_uuid metadata must be a non-empty, trimmed string")
            return document_uuid

    canonical_source = _canonical_document_uuid_source(source_file, document_id)
    return uuid.uuid5(uuid.NAMESPACE_URL, f"{kb_id}/{canonical_source}").hex


class PGVectorDB:
    """Chunk store and search for one knowledge base on PostgreSQL + pgvector."""

    def __init__(self, *, kb_id: str, additional_vector_fields: list[str] | None = None):
        if not isinstance(kb_id, str) or not kb_id:
            raise ValueError(f"PGVectorDB requires a non-empty kb_id, got {kb_id!r}")
        # Field names are interpolated into SQL as column names, so only the fixed field set is accepted.
        resolved_fields = list(additional_vector_fields or [])
        unknown_fields = sorted(set(resolved_fields) - set(KB_VECTOR_FIELDS))
        if unknown_fields:
            raise ValueError(f"Unknown vector fields {unknown_fields}; allowed fields are {list(KB_VECTOR_FIELDS)}")
        self.kb_id = kb_id
        self.additional_vector_fields = resolved_fields
        self._fusion = ReciprocalRankFusion()

    async def fetch_chunk_page(
        self,
        *,
        page: int,
        page_size: int,
        source_file: str | None = None,
        denied_resource_ids: list[str] | None = None,
    ) -> tuple[int, list[Document]]:
        """One page of this KB's chunks ordered by (source_file, chunk_index, id).

        Returns ``(total_count, documents)``. ``source_file`` is the exact
        persisted source identity, not a basename or pattern.
        """
        where_sql = "kb_id = $1::uuid"
        params: list[Any] = [self.kb_id]
        if source_file:
            params.append(source_file)
            where_sql += f" AND source_file = ${len(params)}"
        if denied_resource_ids:
            params.append(sorted(set(denied_resource_ids)))
            denied_param = f"${len(params)}::text[]"
            where_sql += " AND " + managed_file_read_predicate(denied_param)
        page_sql = (
            f"SELECT id, content, chunk_metadata, document_id, chunk_index, source_file, s3_key "
            f"FROM kb_documents WHERE {where_sql} "
            f"ORDER BY source_file, chunk_index, id LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}"
        )
        async with tenant_asyncpg_connection() as conn:
            total_count = cast(
                int, await conn.fetchval(f"SELECT COUNT(*) FROM kb_documents WHERE {where_sql}", *params)
            )
            rows = await conn.fetch(page_sql, *params, page_size, (page - 1) * page_size)
        return total_count, [Document(id=r["id"], content=r["content"], metadata=chunk_metadata(r)) for r in rows]

    async def fetch_neighbor_chunks_batch(
        self,
        requests: list[tuple[str, int, int]],
    ) -> dict[str, list[Document]]:
        """Fetch neighbor chunks for multiple (document_id, center, window) in one round-trip."""
        fetched = await fetch_neighbor_chunks_across_kbs([(self.kb_id, *request) for request in requests])
        return {document_id: chunks for (_kb_id, document_id), chunks in fetched.items()}

    def _prepare_document_chunk_batch(self, batch: DocumentChunkBatch) -> _PreparedDocumentChunkBatch:
        if len(batch.chunks) != len(batch.embeddings):
            raise ValueError(f"Chunks ({len(batch.chunks)}) and embeddings ({len(batch.embeddings)}) count mismatch")
        if not batch.chunks and batch.source_version is None:
            raise ValueError("Empty document batches require an admitted source generation")
        if not batch.document_id:
            raise ValueError("document_id is required")
        if not batch.source_file:
            raise ValueError("source_file is required")
        if not isinstance(batch.s3_key, str) or not batch.s3_key or batch.s3_key != batch.s3_key.strip():
            raise ValueError("s3_key must be a non-empty, trimmed string")
        # Refuse fabricated or cross-KB keys at the write boundary so a caller
        # cannot persist a source object outside this database's KB prefix.
        validate_kb_source_object_key(batch.s3_key, kb_id=self.kb_id)
        if batch.source_version is not None and batch.source_version.document_id != batch.document_id:
            raise ValueError("Source version must refer to the document being indexed")

        native_dimension = len(batch.embeddings[0]) if batch.embeddings else 0
        if batch.embeddings and native_dimension == 0:
            raise ValueError("Embeddings must have a positive dimension")
        if any(len(embedding) != native_dimension for embedding in batch.embeddings):
            raise IndexingError(
                message="Inconsistent embedding dimensions within a single ingestion batch",
                document_count=len(batch.embeddings),
                details={"first_dim": native_dimension, "document_id": batch.document_id},
            )

        def storage_literal(vector: list[float]) -> str:
            return _vec_to_literal(pad_to_storage_dimension(vector, native_dimension=native_dimension))

        document_uuid = _document_uuid_for_source(
            kb_id=self.kb_id,
            source_file=batch.source_file,
            document_id=batch.document_id,
            chunks=batch.chunks,
        )
        field_vectors: dict[str, list[list[float] | None]] = {}
        if batch.title_embeddings is not None and "title" in self.additional_vector_fields:
            field_vectors["title"] = batch.title_embeddings
        for field, vectors in (batch.additional_field_embeddings or {}).items():
            if field in self.additional_vector_fields:
                field_vectors[field] = vectors
        for field, vectors in field_vectors.items():
            if len(vectors) != len(batch.chunks):
                raise ValueError(
                    f"{field} vectors ({len(vectors)}) and chunks ({len(batch.chunks)}) count mismatch "
                    f"for document {batch.document_id!r}"
                )
        field_literals = {
            field: [None if vector is None else storage_literal(vector) for vector in vectors]
            for field, vectors in field_vectors.items()
        }
        records: list[tuple] = []

        for index, (chunk, embedding) in enumerate(zip(batch.chunks, batch.embeddings, strict=True)):
            # The identity columns are the only stored source of these keys.
            md = {key: value for key, value in chunk.metadata.items() if key not in CHUNK_IDENTITY_COLUMNS}
            canonical_id = f"{self.kb_id}:{document_uuid}:{index}"
            records.append(
                (
                    canonical_id,
                    self.kb_id,
                    batch.document_id,
                    index,
                    chunk.content,
                    json.dumps(md),
                    batch.source_file,
                    batch.s3_key,
                    batch.file_hash,
                    storage_literal(embedding),
                    *(field_literals[field][index] if field in field_literals else None for field in KB_VECTOR_FIELDS),
                )
            )

        seen_ids: set[str] = set()
        unique_records: list[tuple] = []
        for record in records:
            if record[0] in seen_ids:
                continue
            seen_ids.add(record[0])
            unique_records.append(record)
        if len(records) != len(unique_records):
            logger.info(f"Deduplicated {len(records) - len(unique_records)} duplicate chunks")

        return _PreparedDocumentChunkBatch(
            document_id=batch.document_id,
            records=unique_records,
            native_dimension=native_dimension,
            source_version=batch.source_version,
            source_file=batch.source_file,
            s3_key=batch.s3_key,
            file_hash=batch.file_hash,
        )

    async def _insert_prepared_document_chunk_batch(
        self,
        conn: asyncpg.Connection,
        batches: list[_PreparedDocumentChunkBatch],
        existing_created_at: dict[str, Any],
    ) -> None:
        records_with_timestamp = [
            (*record, existing_created_at.get(record[0])) for batch in batches for record in batch.records
        ]
        if records_with_timestamp:
            await conn.executemany(
                """
            INSERT INTO kb_documents
            (id, kb_id, document_id, chunk_index, content, chunk_metadata,
             source_file, s3_key, file_hash, embedding,
             title_embedding, description_embedding, context_embedding, created_at)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9, $10::vector,
                    $11::vector, $12::vector, $13::vector, COALESCE($14, NOW()))
            """,
                records_with_timestamp,
            )

    async def _lock_source_batches(
        self, conn: asyncpg.Connection, batches: list[_PreparedDocumentChunkBatch], *, replace_all: bool
    ) -> tuple[list[str], list[str]]:
        """Admit exact generations under the same locks as chunk replacement.

        The KB lock covers missing source rows: registration cannot turn an
        untracked write into an unfenced write while this transaction is open.
        """
        if len({batch.document_id for batch in batches}) != len(batches):
            raise ValueError("Document batches must refer to unique documents")
        kb = await conn.fetchrow(
            "SELECT id, config->>'cache_fingerprint' AS processing_fingerprint "
            "FROM knowledge_bases WHERE id = $1 FOR UPDATE",
            self.kb_id,
        )
        if kb is None:
            raise SourceGenerationConflict("Knowledge base was removed before its index could be published")
        rows = await conn.fetch(
            "SELECT document_id, generation, state, object_key, source_file, checksum_sha256, "
            "processing_fingerprint, replaces_document_id, replaces_generation FROM kb_source_files "
            "WHERE kb_id = $1 AND ($3 OR document_id = ANY($2::text[]) "
            "OR document_id IN (SELECT replaces_document_id FROM kb_source_files "
            "WHERE kb_id=$1 AND document_id=ANY($2::text[]))) ORDER BY document_id FOR UPDATE",
            self.kb_id,
            [batch.document_id for batch in batches],
            replace_all or any(batch.source_version is None for batch in batches),
        )
        sources = {row["document_id"]: row for row in rows}
        batch_ids = {batch.document_id for batch in batches}
        active_ids = {document_id for document_id, source in sources.items() if source["state"] != "removed"}
        if replace_all and active_ids - batch_ids:
            raise SourceGenerationConflict("Rebuild cannot erase source custody outside its generation snapshot")
        replacements: set[str] = set()
        for batch in batches:
            source = sources.get(batch.document_id)
            version = batch.source_version
            if source is None and version is None and not sources:
                continue
            if (
                source is None
                or version is None
                or source["generation"] != version.generation
                or source["state"] == "removed"
                or source["object_key"] != batch.s3_key
                or source["source_file"] != batch.source_file
                or (source["checksum_sha256"] is not None and source["checksum_sha256"] != batch.file_hash)
            ):
                raise SourceGenerationConflict("Source changed or was removed before its index could be published")
            if source["processing_fingerprint"] != kb["processing_fingerprint"]:
                raise SourceGenerationConflict("Processing settings changed before this source could be published")
            target_id = source["replaces_document_id"]
            if target_id is not None:
                target = sources.get(target_id)
                if (
                    replace_all
                    or target is None
                    or target["state"] == "removed"
                    or target["generation"] != source["replaces_generation"]
                    or target_id in batch_ids
                    or target_id in replacements
                ):
                    raise SourceGenerationConflict("Replacement target changed before readable evidence could publish")
                if batch.records:
                    replacements.add(target_id)
        return sorted(sources.keys() & batch_ids), sorted(replacements)

    async def _synchronize_published_index_state(self, conn: asyncpg.Connection) -> None:
        """Preserve management of an empty published KB and reactivate only its new readable index."""
        await conn.execute(
            "WITH index_state AS (SELECT EXISTS (SELECT 1 FROM kb_documents WHERE kb_id = $1) AS has_chunks) "
            "UPDATE knowledge_bases k SET is_active = i.has_chunks, source_index_empty = NOT i.has_chunks, "
            "updated_at = NOW() FROM index_state i WHERE k.id = $1 "
            "AND (k.is_active OR k.source_index_empty) AND k.is_active IS DISTINCT FROM i.has_chunks",
            self.kb_id,
        )

    async def _write_document_chunk_batches(
        self,
        batches: list[_PreparedDocumentChunkBatch],
        *,
        replace_all: bool,
        job_ownership: BatchJobOwnership | None = None,
        publish_index_state: IndexStatePublisher | None = None,
    ) -> int:
        async with tenant_asyncpg_connection() as conn, conn.transaction():
            if job_ownership is not None:
                from framework.batch.job_store import BatchJobClaimLost

                # Order is job, KB, source rows. The job lock makes publication
                # atomic with cancellation/takeover, beyond heartbeat checks.
                if (
                    await conn.fetchval(
                        "SELECT id FROM batch_jobs WHERE id = $1 AND status = 'processing' "
                        "AND claim_token = $2 AND metadata->>'operation' = ANY($4::text[]) "
                        "AND metadata->'config'->>'kb_id' = $3 FOR UPDATE",
                        job_ownership.job_id,
                        job_ownership.token,
                        str(self.kb_id),
                        # A creation's initial build publishes additively under its kb_reindex claim.
                        ["kb_reindex"] if replace_all else ["kb_ingest", "kb_reindex"],
                    )
                    is None
                ):
                    raise BatchJobClaimLost("KB job no longer owns publication for this knowledge base")
            source_ids, replacements = await self._lock_source_batches(conn, batches, replace_all=replace_all)
            document_ids = [batch.document_id for batch in batches] + replacements
            existing_rows = await conn.fetch(
                "SELECT id, created_at FROM kb_documents WHERE kb_id = $1 AND ($3 OR document_id = ANY($2::text[]))",
                self.kb_id,
                document_ids,
                replace_all,
            )
            existing_created_at = {row["id"]: row["created_at"] for row in existing_rows}
            delete_result = await conn.execute(
                "DELETE FROM kb_documents WHERE kb_id = $1 AND ($3 OR document_id = ANY($2::text[]))",
                self.kb_id,
                document_ids,
                replace_all,
            )
            deleted_count = _parse_command_tag_count(delete_result, "DELETE")
            await self._insert_prepared_document_chunk_batch(conn, batches, existing_created_at)
            if replacements:
                await conn.execute(
                    "UPDATE kb_source_files SET state='removed', generation=gen_random_uuid(), "
                    "published_generation=NULL, error_message=NULL, updated_at=NOW() "
                    "WHERE kb_id=$1 AND document_id=ANY($2::text[])",
                    self.kb_id,
                    replacements,
                )
            if source_ids:
                await conn.execute(
                    "UPDATE kb_source_files SET "
                    "state = CASE WHEN document_id = ANY($3::text[]) THEN 'indexed' ELSE 'empty' END, "
                    "published_generation = CASE WHEN document_id = ANY($3::text[]) THEN generation ELSE NULL END, "
                    "replaces_document_id = NULL, replaces_generation = NULL, "
                    "error_message = NULL, updated_at = NOW() WHERE kb_id = $1 AND document_id = ANY($2::text[])",
                    self.kb_id,
                    source_ids,
                    [batch.document_id for batch in batches if batch.records],
                )
            await self._synchronize_published_index_state(conn)
            if publish_index_state is not None:
                await publish_index_state(conn)

        return deleted_count

    async def add_document_chunks(
        self,
        document_id: str,
        chunks: list[Document],
        embeddings: list[list[float]],
        file_hash: str,
        s3_key: str,
        source_file: str,
        title_embeddings: list[list[float] | None] | None = None,
        additional_field_embeddings: dict[str, list[list[float] | None]] | None = None,
        *,
        source_version: SourceVersion | None = None,
        job_ownership: BatchJobOwnership | None = None,
    ) -> None:
        """Add or replace one document's chunks in a single transaction."""
        if not chunks or not embeddings:
            if source_version is not None:
                raise ValueError("Empty extraction must be published explicitly, not indexed as success")
            return
        batch = self._prepare_document_chunk_batch(
            DocumentChunkBatch(
                document_id=document_id,
                chunks=chunks,
                embeddings=embeddings,
                file_hash=file_hash,
                source_file=source_file,
                s3_key=s3_key,
                title_embeddings=title_embeddings,
                additional_field_embeddings=additional_field_embeddings,
                source_version=source_version,
            )
        )
        await self._write_document_chunk_batches([batch], replace_all=False, job_ownership=job_ownership)
        logger.info(f"Added {len(chunks)} chunks for document '{document_id}' to KB '{self.kb_id}'")

    async def add_document_chunk_batches(
        self,
        batches: list[DocumentChunkBatch],
        *,
        job_ownership: BatchJobOwnership | None = None,
    ) -> int:
        """Publish a bounded set of documents atomically, retaining unrelated evidence."""
        prepared = self._prepare_document_chunk_batches(batches)
        deleted_count = await self._write_document_chunk_batches(
            prepared, replace_all=False, job_ownership=job_ownership
        )
        return deleted_count

    def _prepare_document_chunk_batches(self, batches: list[DocumentChunkBatch]) -> list[_PreparedDocumentChunkBatch]:
        if not batches:
            raise ValueError("At least one document batch is required for publication")
        prepared = [self._prepare_document_chunk_batch(batch) for batch in batches]
        dimensions = {batch.native_dimension for batch in prepared if batch.records}
        if len(dimensions) > 1:
            raise IndexingError(
                message="Inconsistent embedding dimensions across document batches",
                document_count=sum(len(batch.records) for batch in prepared),
                details={"dimensions": sorted(dimensions)},
            )
        return prepared

    async def replace_all_document_chunks(
        self,
        batches: list[DocumentChunkBatch],
        *,
        job_ownership: BatchJobOwnership | None = None,
        publish_index_state: IndexStatePublisher | None = None,
    ) -> int:
        """Atomically replace every chunk in this KB with a rebuilt index.

        ``publish_index_state`` runs inside the replacement's transaction, after the chunk swap, so the
        KB lifecycle's state write commits or rolls back with it.
        """
        if not batches:
            raise ValueError("At least one document batch is required for an atomic rebuild")
        return await self._write_document_chunk_batches(
            self._prepare_document_chunk_batches(batches),
            replace_all=True,
            job_ownership=job_ownership,
            publish_index_state=publish_index_state,
        )

    async def publish_empty_source(
        self,
        *,
        version: SourceVersion,
        s3_key: str,
        source_file: str,
        file_hash: str,
        job_ownership: BatchJobOwnership | None = None,
    ) -> int:
        """Publish a zero-text extraction and remove only its admitted generation's chunks."""
        batch = self._prepare_document_chunk_batch(
            DocumentChunkBatch(
                document_id=version.document_id,
                chunks=[],
                embeddings=[],
                source_version=version,
                source_file=source_file,
                s3_key=s3_key,
                file_hash=file_hash,
            )
        )
        deleted_count = await self._write_document_chunk_batches(
            [batch], replace_all=False, job_ownership=job_ownership
        )
        return deleted_count

    async def retire_source(
        self,
        *,
        version: SourceVersion,
        denied_document_ids: tuple[str, ...] = (),
        denied_file_names: tuple[str, ...] = (),
    ) -> SourceRemoval:
        """Retire exact custody and chunks together; original-object cleanup belongs to the caller."""
        async with tenant_asyncpg_connection() as conn, conn.transaction():
            if await conn.fetchval("SELECT id FROM knowledge_bases WHERE id = $1 FOR UPDATE", self.kb_id) is None:
                raise SourceGenerationConflict("Knowledge base was removed before its source could be retired")
            object_key = await conn.fetchval(
                "UPDATE kb_source_files SET state = 'removed', generation = $4, published_generation = NULL, "
                "error_message = NULL, updated_at = NOW() WHERE kb_id = $1 AND document_id = $2 "
                "AND generation = $3 AND state <> 'removed' "
                "AND NOT (document_id=ANY($5::text[])) AND NOT (source_file=ANY($6::text[])) "
                "AND (original_filename IS NULL OR NOT (original_filename=ANY($6::text[]))) RETURNING object_key",
                self.kb_id,
                version.document_id,
                version.generation,
                uuid.uuid4(),
                list(denied_document_ids),
                list(denied_file_names),
            )
            if object_key is None:
                raise SourceGenerationConflict("Source changed or was removed before this removal")
            result = await conn.execute(
                "DELETE FROM kb_documents WHERE kb_id = $1 AND document_id = $2", self.kb_id, version.document_id
            )
            await self._synchronize_published_index_state(conn)
        return SourceRemoval(object_key=object_key, chunks_deleted=_parse_command_tag_count(result, "DELETE"))

    async def source_inventory_is_complete(self) -> bool | None:
        """Validate published source projection in one read; None explicitly identifies an untracked KB."""
        async with tenant_asyncpg_connection() as conn:
            return await conn.fetchval(
                """
                WITH sources AS (
                    SELECT document_id, object_key, source_file, checksum_sha256, state, published_generation
                    FROM kb_source_files WHERE kb_id = $1
                )
                SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM sources) THEN NULL ELSE
                    NOT EXISTS (
                        SELECT 1 FROM kb_documents d LEFT JOIN sources s ON s.document_id = d.document_id
                        WHERE d.kb_id = $1 AND (
                            s.document_id IS NULL OR s.state = 'removed' OR s.published_generation IS NULL
                            OR d.s3_key IS DISTINCT FROM s.object_key OR d.source_file IS DISTINCT FROM s.source_file
                            OR (s.checksum_sha256 IS NOT NULL AND d.file_hash IS DISTINCT FROM s.checksum_sha256)
                        )
                    ) AND NOT EXISTS (
                        SELECT 1 FROM sources s WHERE s.published_generation IS NOT NULL
                          AND NOT EXISTS (SELECT 1 FROM kb_documents d WHERE d.kb_id = $1
                                          AND d.document_id = s.document_id)
                    )
                END
                """,
                self.kb_id,
            )

    async def delete_document_chunks(self, document_id: str) -> int:
        """
        Delete all chunks for a specific document.

        Args:
            document_id: Document identifier

        Returns:
            Number of chunks deleted
        """
        async with tenant_asyncpg_connection() as conn, conn.transaction():
            await self._lock_source_batches(
                conn,
                [
                    _PreparedDocumentChunkBatch(
                        document_id=document_id,
                        records=[],
                        native_dimension=0,
                        source_version=None,
                        source_file="",
                        s3_key="",
                        file_hash="",
                    )
                ],
                replace_all=False,
            )
            result = await conn.execute(
                "DELETE FROM kb_documents WHERE kb_id = $1 AND document_id = $2", self.kb_id, document_id
            )

            deleted_count = _parse_command_tag_count(result, "DELETE")

        logger.info(f"Deleted {deleted_count} chunks for document '{document_id}' from KB '{self.kb_id}'")

        return deleted_count

    async def get_document_info(self, document_id: str) -> dict[str, Any] | None:
        """
        Get file tracking info for a document.

        Args:
            document_id: Document identifier

        Returns:
            Dict with file_hash, s3_key, chunk_count, etc. or None if not found
        """
        async with tenant_asyncpg_connection() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    file_hash,
                    s3_key,
                    source_file,
                    COUNT(*) as chunk_count,
                    MIN(created_at) as created_at,
                    MAX(updated_at) as updated_at
                FROM kb_documents
                WHERE kb_id = $1 AND document_id = $2
                GROUP BY file_hash, s3_key, source_file
                """,
                self.kb_id,
                document_id,
            )

            if not row:
                return None

            return {
                "document_id": document_id,
                "file_hash": row["file_hash"],
                "s3_key": row["s3_key"],
                "source_file": row["source_file"],
                "chunk_count": row["chunk_count"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    async def document_exists(self, document_id: str) -> bool:
        """
        Check if a document is already indexed.

        Args:
            document_id: Document identifier

        Returns:
            True if document has chunks in the database
        """
        info = await self.get_document_info(document_id)
        return info is not None

    async def list_documents(self) -> list[dict[str, Any]]:
        """
        List all documents in this KB with their metadata.

        Returns:
            List of document info dicts
        """
        async with tenant_asyncpg_connection() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    document_id,
                    source_file,
                    s3_key,
                    file_hash,
                    COUNT(*) as chunk_count,
                    MAX(
                        CASE
                            WHEN (chunk_metadata->>'file_size') ~ '^[0-9]+$'
                            THEN (chunk_metadata->>'file_size')::BIGINT
                        END
                    ) as metadata_file_size,
                    MAX(
                        CASE
                            WHEN (chunk_metadata->>'content_length') ~ '^[0-9]+$'
                            THEN (chunk_metadata->>'content_length')::BIGINT
                        END
                    ) as content_length,
                    SUM(OCTET_LENGTH(content))::BIGINT as indexed_size_bytes,
                    MAX(NULLIF(chunk_metadata->>'source_type', '')) as source_type,
                    MAX(NULLIF(chunk_metadata->>'content_type', '')) as content_type,
                    MIN(created_at) as created_at,
                    MAX(updated_at) as updated_at
                FROM kb_documents
                WHERE kb_id = $1
                GROUP BY document_id, source_file, s3_key, file_hash
                ORDER BY MAX(updated_at) DESC
                """,
                self.kb_id,
            )

            return [
                {
                    "document_id": row["document_id"],
                    "source_file": row["source_file"],
                    "s3_key": row["s3_key"],
                    "file_hash": row["file_hash"],
                    "chunk_count": row["chunk_count"],
                    "metadata_file_size": row["metadata_file_size"],
                    "content_length": row["content_length"],
                    "indexed_size_bytes": row["indexed_size_bytes"],
                    "source_type": row["source_type"],
                    "content_type": row["content_type"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
                for row in rows
            ]

    async def _semantic_search(
        self,
        query_embedding: list[float],
        top_k: int,
        metadata_filters: dict | None = None,
        title_alpha: float | None = None,
        field_alphas: dict[str, float] | None = None,
        denied_resource_ids: list[str] | None = None,
    ) -> list[tuple[Document, float]]:
        """
        Return the blended-cosine candidate pool for ``top_k`` requested results.

        The returned list holds up to ``max(top_k * PGVECTOR_SEMANTIC_OVERFETCH,
        PGVECTOR_SEMANTIC_CANDIDATE_FLOOR)`` rows — the caller (``search``)
        applies the threshold gate to this pool and cuts to ``top_k``
        afterwards, so post-threshold survivors can still fill ``top_k``.

        Score contract — one canonical relevance score, no intermediate gating:

        * ``similarity`` is a single LINEAR weighted sum of per-source cosine
          similarities: ``Σ wᵢ·simᵢ`` over only the terms whose embedding column
          exists on this KB (body always; title/section and each configured
          field only when present). This is NOT the older sequential convex
          ``(1-α)·body + α·field`` chain; with default weights the ranking math
          differs even before any threshold.
        * Weights are renormalized to sum to 1.0 over exactly those EMITTED
          terms, so a body-only KB yields ``similarity == raw_cosine`` (no
          ``(1 - title_alpha - Σ field_alphas)`` down-scaling that silently sank
          scores below ``threshold``). The body weight is the clamped residual
          and absorbs any title/field budget without a backing column; a fully
          degenerate config falls back to a pure body cosine score.
        * No threshold is applied here. The single threshold cut lives in
          ``search`` and runs on this score after optional freshness
          decay and before RRF fusion.

        Candidates come from index-eligible ANN probes (bare
        ``col <=> $vec`` ORDER BY, satisfiable by the HNSW
        ``vector_cosine_ops`` indexes): always the body probe, plus one probe
        per title/field term whose renormalized weight is significant. Their PK
        sets are unioned and the blended re-rank runs over only that superset,
        so the planner never degrades to a full scan + in-memory sort and a
        high-title / low-body chunk the body probe alone would miss is still
        recalled (the field probe surfaces it before the blended re-rank).

        Every KB of a tenant shares one table and one HNSW index per vector
        column, so each probe is a filtered ANN scan. The probes run with
        ``hnsw.iterative_scan = relaxed_order``: when the first ``ef_search``
        neighbours hold too few rows of this KB (or too few that pass the
        metadata filters), the scan keeps walking the graph until each probe
        has its full candidate count or ``hnsw.max_scan_tuples`` tuples were
        visited. Relaxed order is safe because the outer query re-ranks the
        candidates by blended similarity.
        """
        # Push every filter into the DB so selectivity is applied BEFORE each
        # probe's ``LIMIT`` cut — otherwise a selective metadata filter against
        # the top vector matches can silently return zero rows even when
        # matching documents exist further down the ranking.
        params: list[Any] = [self.kb_id]
        where_parts: list[str] = ["kb_id = $1"]
        if denied_resource_ids:
            params.append(sorted(set(denied_resource_ids)))
            where_parts.append(managed_file_read_predicate(f"${len(params)}::text[]"))
        meta_where, meta_params = compile_metadata_filters(metadata_filters, start_param=len(params) + 1)
        if meta_where:
            where_parts.append(meta_where)
            params.extend(meta_params)
        where_clause = " AND ".join(where_parts)

        local_title_alpha = max(0.0, float(title_alpha) if title_alpha is not None else 0.0)
        local_field_alphas = {
            f: max(0.0, float(a)) for f, a in (field_alphas or {}).items() if f in self.additional_vector_fields
        }
        has_title = local_title_alpha > 0.0 and "title" in self.additional_vector_fields

        # Renormalize the blend weights over exactly the EMITTED terms so they
        # sum to 1.0. The body weight is the clamped residual after the
        # title/field budget that actually has a backing column; for a plain KB
        # this is 1.0, so ``similarity == raw_cosine``.
        raw_weights: list[tuple[str, float]] = [
            (
                "body",
                max(
                    0.0,
                    1.0 - (local_title_alpha if has_title else 0.0) - sum(local_field_alphas.values()),
                ),
            )
        ]
        if has_title:
            raw_weights.append(("title", local_title_alpha))
        raw_weights.extend((f"field:{f}", a) for f, a in local_field_alphas.items())

        weight_sum = sum(w for _, w in raw_weights)
        divisor = max(weight_sum, 1e-9)
        norm_weights = {name: max(w / divisor, 1e-9) if w > 0.0 else 0.0 for name, w in raw_weights}

        # asyncpg can't bind a vector param directly; pass pgvector literals.
        # Weights are bound too (never f-string-interpolated) so the plan stays
        # cache-friendly and float repr can't malform the SQL. Existing filter
        # params come first to keep their positions stable.
        bind_params: list[Any] = list(params)

        def _bind_vec(vec: list[float]) -> str:
            bind_params.append(_vec_to_literal(vec))
            return f"${len(bind_params)}::vector"

        def _bind_weight(w: float) -> str:
            bind_params.append(w)
            return f"${len(bind_params)}"

        body_vec_ph = _bind_vec(query_embedding)
        blend_terms = [f"COALESCE((1 - (t.embedding <=> {body_vec_ph})), 0) * {_bind_weight(norm_weights['body'])}"]

        # Each significant title/field term contributes its own index-eligible
        # ANN probe (bare distance ORDER BY on its HNSW-indexed column) to widen
        # recall; below the significance floor the term still scores but doesn't
        # add a probe. ``probes`` holds (col, vec_placeholder) for the candidate
        # UNION; ``cand`` is bound once per probe.
        probes: list[tuple[str, str]] = []

        if has_title:
            title_col = "title_embedding"
            title_ph = _bind_vec(query_embedding)
            blend_terms.append(
                f"COALESCE((1 - (t.{title_col} <=> {title_ph})), 0) * {_bind_weight(norm_weights['title'])}"
            )
            if norm_weights["title"] >= settings.PGVECTOR_FIELD_PROBE_MIN_WEIGHT:
                probes.append((title_col, title_ph))

        for field in local_field_alphas:
            col = f"{field}_embedding"
            field_ph = _bind_vec(query_embedding)
            w_name = f"field:{field}"
            blend_terms.append(f"COALESCE((1 - (t.{col} <=> {field_ph})), 0) * {_bind_weight(norm_weights[w_name])}")
            if norm_weights[w_name] >= settings.PGVECTOR_FIELD_PROBE_MIN_WEIGHT and col not in {c for c, _ in probes}:
                probes.append((col, field_ph))

        # The blended re-rank runs over the union of PK candidate sets, so the
        # effective ef_search must be at least the per-probe candidate count or
        # the HNSW graph traversal caps each probe below ``cand``.
        # ef_search is itself bounded by PGVECTOR_HNSW_EF_SEARCH_MAX, so the
        # per-probe ``LIMIT`` is clamped to that same ceiling.
        cand = max(top_k * settings.PGVECTOR_SEMANTIC_OVERFETCH, settings.PGVECTOR_SEMANTIC_CANDIDATE_FLOOR)
        effective_ef = min(max(settings.PGVECTOR_HNSW_EF_SEARCH, cand), settings.PGVECTOR_HNSW_EF_SEARCH_MAX)
        cand = min(cand, effective_ef)
        bind_params.append(cand)
        cand_ph = f"${len(bind_params)}"

        # Body probe is always present; field probes are unioned in. Each branch
        # is independently HNSW-eligible (bare ``col <=> $vec`` ORDER BY) and
        # restricted to the same filters; ``id`` is the PK so the union of PK
        # sets is the exact candidate superset for the blended re-rank.
        union_branches = [
            f"(SELECT id FROM kb_documents WHERE {where_clause} AND embedding IS NOT NULL "
            f"ORDER BY embedding <=> {body_vec_ph} LIMIT {cand_ph})"
        ]
        for col, vec_ph in probes:
            union_branches.append(
                f"(SELECT id FROM kb_documents WHERE {where_clause} AND {col} IS NOT NULL "
                f"ORDER BY {col} <=> {vec_ph} LIMIT {cand_ph})"
            )
        cand_union = " UNION ".join(union_branches)

        # The outer LIMIT reuses ``cand``: the whole candidate pool is
        # returned — the caller's threshold gate + final top_k cut run on it
        # (see method docstring).
        blended_expr = " + ".join(blend_terms)
        sql_final = (
            f"SELECT t.id, t.content, t.chunk_metadata, t.document_id, t.chunk_index, t.source_file, t.s3_key, "
            f"({blended_expr}) AS similarity "
            "FROM kb_documents AS t "
            f"WHERE t.id = ANY(ARRAY(SELECT id FROM ({cand_union}) AS cand)) "
            f"ORDER BY similarity DESC NULLS LAST, t.id ASC LIMIT {cand_ph}"
        )

        # SET LOCAL lasts only for the explicit transaction, so the HNSW scan
        # settings apply to this query alone and never to the pooled session.
        async with tenant_asyncpg_connection() as conn, conn.transaction():
            await _require_iterative_index_scan(conn)
            await conn.execute(
                f"SET LOCAL hnsw.ef_search = {effective_ef}; "
                "SET LOCAL hnsw.iterative_scan = relaxed_order; "
                f"SET LOCAL hnsw.max_scan_tuples = {settings.PGVECTOR_HNSW_MAX_SCAN_TUPLES}"
            )
            rows = await conn.fetch(sql_final, *bind_params)

        results: list[tuple[Document, float]] = []
        for row in rows:
            similarity = float(row["similarity"]) if row["similarity"] is not None else 0.0
            md = chunk_metadata(row) | {"source": "semantic", "semantic_score": similarity}
            results.append((Document(id=row["id"], content=row["content"], metadata=md), similarity))
        return results

    async def fetch_embeddings_by_ids(self, ids: list[str]) -> dict[str, list[float]]:
        """Fetch stored vector embeddings for final result ids of this KB."""
        if not ids:
            return {}
        async with tenant_asyncpg_connection() as conn:
            rows = await conn.fetch(
                "SELECT id, embedding FROM kb_documents WHERE kb_id = $1 AND id = ANY($2::text[])",
                self.kb_id,
                ids,
            )

        embeddings: dict[str, list[float]] = {}
        for row in rows:
            raw_embedding = row["embedding"]
            if raw_embedding is None:
                continue
            if isinstance(raw_embedding, str):
                parsed = json.loads(raw_embedding)
            elif isinstance(raw_embedding, list):
                parsed = raw_embedding
            else:
                parsed = list(raw_embedding)
            if not isinstance(parsed, list):
                raise ValueError(f"Stored embedding for document {row['id']!r} is not a list")
            embeddings[str(row["id"])] = [float(value) for value in parsed]
        return embeddings

    async def _keyword_search(
        self,
        query: str,
        top_k: int,
        metadata_filters: dict | None = None,
        denied_resource_ids: list[str] | None = None,
    ) -> list[tuple[Document, float]]:
        """
        Perform keyword search using PostgreSQL full-text search (FTS).

        Args:
            query: Search query string
            top_k: Number of results to return
            metadata_filters: Optional metadata filters (pushed into the SQL
                WHERE clause so they apply before ``LIMIT top_k``)

        Returns:
            List of (document, score) tuples from keyword search
        """
        if not query or not query.strip():
            return []

        params: list[Any] = [query.strip(), self.kb_id]
        where_parts: list[str] = ["content_tsvector @@ websearch_to_tsquery('english', $1)", "kb_id = $2"]

        if denied_resource_ids:
            params.append(sorted(set(denied_resource_ids)))
            where_parts.append(managed_file_read_predicate(f"${len(params)}::text[]"))
        meta_where, meta_params = compile_metadata_filters(metadata_filters, start_param=len(params) + 1)
        if meta_where:
            where_parts.append(meta_where)
            params.extend(meta_params)

        where_clause = " AND ".join(where_parts)

        # Use ts_rank_cd (cover density) for lexical ordering of admitted rows.
        # Flag 32 applies rank / (rank + 1), bounding the direct PostgreSQL rank
        # without changing its order. The FTS predicate is the admission boundary;
        # this rank is not compared with cosine similarity or used as a cutoff.
        # websearch_to_tsquery keeps AND semantics between terms (and supports
        # quoted phrases / OR / negation) instead of forcing every term to OR,
        # which floods RRF with single-term-only matches.
        sql = f"""
            SELECT id, content, chunk_metadata, document_id, chunk_index, source_file, s3_key,
                   ts_rank_cd(
                       content_tsvector,
                       websearch_to_tsquery('english', $1),
                       32
                   ) as rank
            FROM kb_documents
            WHERE {where_clause}
            ORDER BY rank DESC, id ASC
            LIMIT ${len(params) + 1}
        """
        params.append(top_k)

        async with tenant_asyncpg_connection() as conn:
            rows = await conn.fetch(sql, *params)

        results: list[tuple[Document, float]] = []
        for row in rows:
            rank = float(row["rank"]) if row["rank"] is not None else 0.0
            md = chunk_metadata(row) | {
                "source": "keyword",
                "search_source": "keyword",
                "ts_rank_score": rank,
                "fts_rank": rank,
            }
            results.append((Document(id=row["id"], content=row["content"], metadata=md), rank))
        return results

    async def document_count(self) -> int:
        """Return the number of chunks stored for this KB; query errors propagate."""
        async with tenant_asyncpg_connection() as conn:
            return cast(int, await conn.fetchval("SELECT COUNT(*) FROM kb_documents WHERE kb_id = $1", self.kb_id))

    async def distinct_source_files(self) -> set[str]:
        """Return distinct ``source_file`` identities indexed for this KB."""
        async with tenant_asyncpg_connection() as conn:
            rows = await conn.fetch("SELECT DISTINCT source_file FROM kb_documents WHERE kb_id = $1", self.kb_id)
        return {row["source_file"] for row in rows}

    async def cache_fingerprints(self) -> set[str]:
        """Return distinct KB cache fingerprints stored on indexed chunks."""
        async with tenant_asyncpg_connection() as conn:
            rows = await conn.fetch(
                """
                SELECT DISTINCT chunk_metadata->>'kb_cache_fingerprint' AS fingerprint
                FROM kb_documents
                WHERE kb_id = $1
                """,
                self.kb_id,
            )
        return {str(row["fingerprint"]) if row["fingerprint"] else MISSING_CACHE_FINGERPRINT for row in rows}

    async def backfill_cache_fingerprint(self, fingerprint: str) -> int:
        """Stamp `fingerprint` onto chunks that have no cache fingerprint.

        Migrates chunks indexed before fingerprint tracking existed without
        forcing a full re-embed. Only touches rows missing the key, so
        chunks bearing a different (stale-config) fingerprint still trigger
        a real rebuild.
        """
        async with tenant_asyncpg_connection() as conn:
            result = await conn.execute(
                """
                UPDATE kb_documents
                SET chunk_metadata = COALESCE(chunk_metadata, '{}'::jsonb)
                                     || jsonb_build_object('kb_cache_fingerprint', $2::text),
                    updated_at = CURRENT_TIMESTAMP
                WHERE kb_id = $1
                  AND chunk_metadata->>'kb_cache_fingerprint' IS NULL
                """,
                self.kb_id,
                fingerprint,
            )
        return _parse_command_tag_count(result, "UPDATE")

    async def fetch_document_by_id(self, doc_id: str) -> Document | None:
        """Look up one chunk of this KB by id; ``None`` is a miss and query errors propagate."""
        async with tenant_asyncpg_connection() as conn:
            row = await conn.fetchrow(
                "SELECT id, content, chunk_metadata, source_file, document_id, chunk_index, s3_key "
                "FROM kb_documents WHERE id = $1 AND kb_id = $2",
                doc_id,
                self.kb_id,
            )
        if row is None:
            return None
        return Document(id=row["id"], content=row["content"], metadata=chunk_metadata(row))

    def _storage_query_embedding(self, query_embedding: list[float]) -> list[float]:
        """Zero-extend a query vector to the storage width; a wider or empty vector is a typed search error."""
        try:
            return pad_to_storage_dimension(query_embedding, native_dimension=len(query_embedding))
        except EmbeddingDimensionError as exc:
            raise VectorDBError(
                message=f"Query embedding for KB {self.kb_id!r} cannot be searched: {exc}",
                db_type="pgvector",
                operation="search",
                details={"kb_id": self.kb_id, "got_dim": len(query_embedding)},
                retryable=False,
            ) from exc

    async def search(
        self,
        query_embedding: list[float],
        top_k: int,
        threshold: float,
        query: str,
        search_type: Literal["semantic", "keyword", "hybrid"] = "hybrid",
        metadata_filters: dict | None = None,
        alpha: float | None = None,
        rrf_k: int | None = None,
        freshness_boost: bool | None = None,
        freshness_half_life_days: float | None = None,
        title_alpha: float | None = None,
        field_alphas: dict[str, float] | None = None,
        denied_resource_ids: list[str] | None = None,
    ) -> list[tuple[Document, float]]:
        """Return up to ``top_k`` (document, score) results for one query.

        Score contract: relevance and freshness are separate axes.
        ``threshold`` gates the undecayed blended cosine of the semantic
        branch. It runs before freshness decay and before RRF fusion, so decay
        (always <= 1) never pulls an aged-but-relevant chunk under the gate and
        a strong keyword-only hit is never dropped by a semantic threshold.

        The returned score depends on ``search_type``:

        - ``semantic`` / ``keyword``: the relevance score, multiplied by the
          freshness decay when ``freshness_boost`` is set.
        - ``hybrid``: the RRF-fused score (sum of ``alpha``-weighted
          ``1 / (rrf_k + rank)``). Freshness decay shapes only each branch's
          ranking before fusion. A branch whose ``alpha`` weight is zero is not
          run. Scores are not comparable across ``search_type`` values.

        Surrounding-chunk context expansion happens at the KB's final result
        stage, never here.
        """
        if search_type not in ("semantic", "keyword", "hybrid"):
            raise ValueError(f"Unsupported search_type {search_type!r}")
        if freshness_boost and freshness_half_life_days is None:
            raise ValueError("freshness_boost requires freshness_half_life_days")

        run_semantic = search_type == "semantic" or (search_type == "hybrid" and alpha != 0.0)
        run_keyword = search_type == "keyword" or (search_type == "hybrid" and alpha != 1.0)
        if run_semantic:
            query_embedding = self._storage_query_embedding(query_embedding)

        async def semantic_branch() -> list[tuple[Document, float]]:
            if not run_semantic:
                return []
            candidates = await self._semantic_search(
                query_embedding,
                top_k,
                metadata_filters,
                title_alpha=title_alpha,
                field_alphas=field_alphas,
                denied_resource_ids=denied_resource_ids,
            )
            if threshold <= 0.0:
                return candidates
            return [(doc, score) for doc, score in candidates if score >= threshold]

        async def keyword_branch() -> list[tuple[Document, float]]:
            if not run_keyword:
                return []
            return await self._keyword_search(query, top_k, metadata_filters, denied_resource_ids=denied_resource_ids)

        semantic_results, keyword_results = await asyncio.gather(semantic_branch(), keyword_branch())
        if freshness_boost:
            semantic_results = apply_freshness_boost(semantic_results, freshness_half_life_days)
            keyword_results = apply_freshness_boost(keyword_results, freshness_half_life_days)

        if search_type == "semantic":
            results = semantic_results
        elif search_type == "keyword":
            results = keyword_results
        else:
            results = self._fusion.fuse(semantic_results, keyword_results, alpha=alpha, rrf_k=rrf_k)

        results.sort(key=lambda item: (-item[1], item[0].id))
        return results[:top_k]


async def fetch_neighbor_chunks_across_kbs(
    requests: list[tuple[str, str, int, int]],
) -> dict[tuple[str, str], list[Document]]:
    """Fetch the chunk windows ``(kb_id, document_id, center, window)`` of any number of KBs in one SELECT.

    Every KB of a tenant shares the ``kb_documents`` table, so the round trips do not grow with the number
    of KBs or documents. Returns each ``(kb_id, document_id)`` window's chunks in ``chunk_index`` order.
    """
    if not requests:
        return {}
    conditions: list[str] = []
    params: list[object] = []
    for kb_id, document_id, center, window in requests:
        base = len(params)
        conditions.append(
            f"(kb_id = ${base + 1}::uuid AND document_id = ${base + 2} "
            f"AND chunk_index BETWEEN ${base + 3} AND ${base + 4})"
        )
        params.extend([kb_id, document_id, max(center - window, 0), center + window])
    async with tenant_asyncpg_connection() as conn:
        rows = await conn.fetch(
            "SELECT id, content, chunk_metadata, source_file, chunk_index, document_id, s3_key, kb_id "
            f"FROM kb_documents WHERE {' OR '.join(conditions)} "
            "ORDER BY kb_id, document_id, chunk_index ASC",
            *params,
        )
    fetched: dict[tuple[str, str], list[Document]] = {}
    for row in rows:
        fetched.setdefault((str(row["kb_id"]), row["document_id"]), []).append(
            Document(id=row["id"], content=row["content"], metadata=chunk_metadata(row))
        )
    return fetched
