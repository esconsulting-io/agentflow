"""
PostgreSQL + pgvector chunk store.

``PGVectorDB`` writes and reads the chunks of one knowledge base. ``search_chunks`` ranks the chunks of any
number of a tenant's knowledge bases in one statement over the shared ``kb_documents`` table: filtered HNSW
probes for the semantic lists and PostgreSQL full-text search for the keyword lists.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import json
from typing import TYPE_CHECKING, Any, Literal, cast
import uuid

import asyncpg

from config.settings import settings
from framework.batch.job_store import BatchJobClaimLost
from framework.database.bounded_transaction import TimeoutProfile, apply_profile_asyncpg
from framework.database.connection import resolved_tenant_name, tenant_asyncpg_connection
from framework.knowledge.base import Document
from framework.knowledge.exceptions import IndexingError, VectorDBError
from framework.knowledge.file_access import managed_file_read_predicate
from framework.knowledge.kb_config import KB_VECTOR_FIELDS, TextSearchConfiguration
from framework.knowledge.kb_object_purge import request_object_purge_on_connection
from framework.knowledge.kb_source_objects import validate_kb_source_object_key
from framework.knowledge.metadata_filters import compile_metadata_filters
from framework.knowledge.source_files import SourceGenerationConflict, SourceRemoval, SourceVersion
from framework.knowledge.vectordb.reads import CHUNK_IDENTITY_COLUMNS, chunk_metadata
from framework.llm.embedding_dimensions import EmbeddingDimensionError, pad_to_storage_dimension
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_histogram
from framework.utils.lru_cache import LruCache

if TYPE_CHECKING:
    from framework.batch.job_store import BatchJobOwnership

logger = get_logger()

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
_iterative_scan_verified_tenants: LruCache[str | None, bool] = LruCache(max_weight=1024)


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
    _iterative_scan_verified_tenants.set(tenant, True)


def _document_uuid(*, kb_id: str, source_file: str) -> str:
    """The document segment of chunk ids: ``uuid5`` of ``{kb_id}/{source_file}``.

    Chunk ``i`` of a document is stored as ``{kb_id}:{document_uuid}:{i}``, so a source keeps its chunk ids
    whichever path (full build, incremental add, reindex) writes it.
    """
    return uuid.uuid5(uuid.NAMESPACE_URL, f"{kb_id}/{source_file}").hex


def _chunk_cache_fingerprint(metadata: dict[str, Any]) -> str | None:
    """The processing fingerprint a build stamped on the chunk, stored in its own column; absent on legacy chunks."""
    fingerprint = metadata.get("kb_cache_fingerprint")
    if fingerprint is not None and not isinstance(fingerprint, str):
        raise ValueError("kb_cache_fingerprint must be a string")
    return fingerprint


class PGVectorDB:
    """Chunk store for one knowledge base on PostgreSQL + pgvector."""

    def __init__(self, *, kb_id: str, embedding_model: str, additional_vector_fields: list[str] | None = None):
        """``embedding_model`` names the model whose vectors this store writes; every chunk row records it."""
        if not isinstance(kb_id, str) or not kb_id:
            raise ValueError(f"PGVectorDB requires a non-empty kb_id, got {kb_id!r}")
        if not isinstance(embedding_model, str) or not embedding_model or embedding_model != embedding_model.strip():
            raise ValueError(f"PGVectorDB requires an exact embedding_model, got {embedding_model!r}")
        # Field names are interpolated into SQL as column names, so only the fixed field set is accepted.
        resolved_fields = list(additional_vector_fields or [])
        unknown_fields = sorted(set(resolved_fields) - set(KB_VECTOR_FIELDS))
        if unknown_fields:
            raise ValueError(f"Unknown vector fields {unknown_fields}; allowed fields are {list(KB_VECTOR_FIELDS)}")
        self.kb_id = kb_id
        self.embedding_model = embedding_model
        self.additional_vector_fields = resolved_fields

    async def fetch_chunk_page(
        self,
        *,
        limit: int,
        after_chunk_id: str | None = None,
        source_file: str | None = None,
        denied_resource_ids: list[str] | None = None,
    ) -> tuple[int, list[Document]]:
        """Up to ``limit`` of this KB's chunks ordered by (source_file, chunk_index, id), after ``after_chunk_id``.

        Returns ``(total_count, documents)``; the total counts every matching chunk, not only those after the anchor.
        The anchor is a chunk id from an earlier page; a page after an anchor that has since been deleted is empty.
        ``source_file`` is the exact persisted source identity, not a basename or pattern.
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
        anchor = len(params) + 1
        page_sql = (
            f"SELECT id, content, chunk_metadata, document_id, chunk_index, source_file, s3_key "  # noqa: S608  # QRY-5[bind-placeholder]: where_sql holds literal clauses, $N placeholders and the validated denied-id predicate
            f"FROM kb_documents WHERE {where_sql} AND (${anchor}::text IS NULL OR (source_file, chunk_index, id) > "
            f"(SELECT a.source_file, a.chunk_index, a.id FROM kb_documents a "
            f"WHERE a.kb_id = $1::uuid AND a.id = ${anchor})) "
            f"ORDER BY source_file, chunk_index, id LIMIT ${anchor + 1}"
        )
        async with tenant_asyncpg_connection() as conn:
            total_count = cast(
                int,
                await conn.fetchval(f"SELECT COUNT(*) FROM kb_documents WHERE {where_sql}", *params),  # noqa: S608  # QRY-5[bind-placeholder]: where_sql holds literal clauses, $N placeholders and the validated denied-id predicate
            )
            rows = await conn.fetch(page_sql, *params, after_chunk_id, limit)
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

        document_uuid = _document_uuid(kb_id=self.kb_id, source_file=batch.source_file)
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
                    self.embedding_model,
                    _chunk_cache_fingerprint(chunk.metadata),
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
             title_embedding, description_embedding, context_embedding,
             embedding_model, kb_cache_fingerprint, created_at)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9, $10::vector,
                    $11::vector, $12::vector, $13::vector, $14, $15, COALESCE($16, NOW()))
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
        if await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM knowledge_base_object_deletions "
            "WHERE kb_id=$1 AND completed_at IS NULL AND object_keys && $2::text[])",
            self.kb_id,
            [batch.s3_key for batch in batches if batch.s3_key],
        ):
            raise SourceGenerationConflict("Source object cleanup is pending; retry after its receipt completes")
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
        """Preserve management of an empty published KB and republish only its new readable index.

        Only publication moves; ``archived_at`` (a retired system KB) is never cleared here.
        """
        await conn.execute(
            "WITH index_state AS (SELECT EXISTS (SELECT 1 FROM kb_documents WHERE kb_id = $1) AS has_chunks) "
            "UPDATE knowledge_bases k SET published_at = CASE WHEN i.has_chunks THEN NOW() END, "
            "source_index_empty = NOT i.has_chunks, updated_at = NOW() FROM index_state i WHERE k.id = $1 "
            "AND (k.published_at IS NOT NULL OR k.source_index_empty) "
            "AND (k.published_at IS NOT NULL) IS DISTINCT FROM i.has_chunks",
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
            # Order is job, KB, source rows. The job lock makes publication
            # atomic with cancellation/takeover, beyond heartbeat checks.
            if job_ownership is not None and (
                await conn.fetchval(
                    "SELECT id FROM batch_jobs WHERE id = $1 AND status = 'processing' "
                    "AND claim_token = $2 AND operation = ANY($4::text[]) "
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
                "SELECT id, created_at, s3_key, chunk_metadata #>> '{kb_source_text,object_key}' AS extracted_key "
                "FROM kb_documents WHERE kb_id = $1 "
                "AND ($3 OR document_id = ANY($2::text[]))",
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

            retired_keys = (
                await conn.fetch(
                    "SELECT object_key FROM kb_source_files WHERE kb_id=$1 AND document_id=ANY($2::text[])",
                    self.kb_id,
                    replacements,
                )
                if replacements
                else []
            )
            await request_object_purge_on_connection(
                conn,
                kb_id=self.kb_id,
                object_keys=[row["s3_key"] for row in existing_rows if row["s3_key"]]
                + [row["extracted_key"] for row in existing_rows if row["extracted_key"]]
                + [row["object_key"] for row in retired_keys],
                removed_document_ids=[],
            )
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
        """Retire custody/chunks and enqueue exact original cleanup in one transaction."""
        async with tenant_asyncpg_connection() as conn, conn.transaction():
            if await conn.fetchval("SELECT id FROM knowledge_bases WHERE id = $1 FOR UPDATE", self.kb_id) is None:
                raise SourceGenerationConflict("Knowledge base was removed before its source could be retired")
            retired_source = await conn.fetchrow(
                "UPDATE kb_source_files SET state = 'removed', generation = $4, published_generation = NULL, "
                "error_message = NULL, updated_at = NOW() WHERE kb_id = $1 AND document_id = $2 "
                "AND generation = $3 AND state <> 'removed' "
                "AND NOT (document_id=ANY($5::text[])) AND NOT (source_file=ANY($6::text[])) "
                "AND (original_filename IS NULL OR NOT (original_filename=ANY($6::text[]))) RETURNING object_key, "
                "ARRAY(SELECT DISTINCT chunk_metadata #>> '{kb_source_text,object_key}' FROM kb_documents "
                "WHERE kb_id=$1 AND document_id=$2 AND chunk_metadata #>> '{kb_source_text,object_key}' IS NOT NULL) "
                "AS extracted_keys",
                self.kb_id,
                version.document_id,
                version.generation,
                uuid.uuid4(),
                list(denied_document_ids),
                list(denied_file_names),
            )
            if retired_source is None:
                raise SourceGenerationConflict("Source changed or was removed before this removal")
            object_key = retired_source["object_key"]

            deletion_ids = await request_object_purge_on_connection(
                conn,
                kb_id=self.kb_id,
                object_keys=[object_key, *retired_source["extracted_keys"]],
                removed_document_ids=[version.document_id],
            )
            result = await conn.execute(
                "DELETE FROM kb_documents WHERE kb_id = $1 AND document_id = $2", self.kb_id, version.document_id
            )
            await self._synchronize_published_index_state(conn)
        return SourceRemoval(
            object_key=object_key,
            chunks_deleted=_parse_command_tag_count(result, "DELETE"),
            deletion_id=uuid.UUID(deletion_ids[0]) if deletion_ids else None,
        )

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
        """Delete one document's chunks under the source-generation guards."""
        return await self.delete_document_chunks_many([document_id])

    async def delete_document_chunks_many(self, document_ids: list[str]) -> int:
        """Delete an exact document set atomically with bounded database round trips."""
        selected = list(dict.fromkeys(document_ids))
        if not selected:
            return 0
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
                    for document_id in selected
                ],
                replace_all=False,
            )

            retired_keys = await conn.fetch(
                "SELECT DISTINCT s3_key FROM kb_documents WHERE kb_id=$1 "
                "AND document_id=ANY($2::text[]) AND s3_key IS NOT NULL AND s3_key<>'' UNION "
                "SELECT DISTINCT chunk_metadata #>> '{kb_source_text,object_key}' AS s3_key FROM kb_documents "
                "WHERE kb_id=$1 AND document_id=ANY($2::text[]) "
                "AND chunk_metadata #>> '{kb_source_text,object_key}' IS NOT NULL",
                self.kb_id,
                selected,
            )
            await request_object_purge_on_connection(
                conn,
                kb_id=self.kb_id,
                object_keys=[row["s3_key"] for row in retired_keys],
                removed_document_ids=selected,
            )
            result = await conn.execute(
                "DELETE FROM kb_documents WHERE kb_id = $1 AND document_id = ANY($2::text[])", self.kb_id, selected
            )
            deleted_count = _parse_command_tag_count(result, "DELETE")
        logger.info(f"Deleted {deleted_count} chunks for {len(selected)} documents from KB '{self.kb_id}'")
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

    async def list_documents(
        self,
        *,
        limit: int | None = None,
        after_document_id: str | None = None,
        denied_resource_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """
        List all documents in this KB with their metadata.

        Returns:
            List of document info dicts
        """
        predicate = managed_file_read_predicate("$3::text[]")
        async with tenant_asyncpg_connection() as conn:
            rows = await conn.fetch(
                f"""
                WITH page AS MATERIALIZED (
                    SELECT DISTINCT document_id
                    FROM kb_documents
                    WHERE kb_id = $1
                      AND ($2::text IS NULL OR document_id > $2)
                      AND {predicate}
                      AND regexp_replace(source_file, '^.*/', '') <> ALL($3::text[])
                    ORDER BY document_id
                    LIMIT $4
                )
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
                  AND document_id IN (SELECT document_id FROM page)
                  AND {predicate}
                  AND regexp_replace(source_file, '^.*/', '') <> ALL($3::text[])
                GROUP BY document_id, source_file, s3_key, file_hash
                ORDER BY {"MAX(updated_at) DESC, document_id" if limit is None else "document_id"}
                """,  # noqa: S608  # QRY-5[sql-builder]: managed_file_read_predicate with a literal placeholder; literal ORDER BY
                self.kb_id,
                after_document_id,
                [] if denied_resource_ids is None else denied_resource_ids,
                limit,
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

    async def document_count(self) -> int:
        """Return the number of chunks stored for this KB; query errors propagate."""
        async with tenant_asyncpg_connection() as conn:
            return cast(int, await conn.fetchval("SELECT COUNT(*) FROM kb_documents WHERE kb_id = $1", self.kb_id))

    async def distinct_source_files(self) -> set[str]:
        """Return distinct ``source_file`` identities indexed for this KB."""
        async with tenant_asyncpg_connection() as conn:
            rows = await conn.fetch("SELECT DISTINCT source_file FROM kb_documents WHERE kb_id = $1", self.kb_id)
        return {row["source_file"] for row in rows}

    async def cache_fingerprints(self) -> set[str | None]:
        """Return distinct KB cache fingerprints stored on indexed chunks; ``None`` stands for chunks without one."""
        async with tenant_asyncpg_connection() as conn:
            rows = await conn.fetch(
                """
                SELECT DISTINCT kb_cache_fingerprint AS fingerprint
                FROM kb_documents
                WHERE kb_id = $1
                """,
                self.kb_id,
            )
        return {row["fingerprint"] for row in rows}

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
            "SELECT id, content, chunk_metadata, source_file, chunk_index, document_id, s3_key, kb_id "  # noqa: S608  # QRY-5[bind-placeholder]: $N placeholders only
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


@dataclass(frozen=True)
class ChunkSearchTarget:
    """One knowledge base of a chunk search, with its own query vectors, vector-field weights and access denials.

    ``embedding_space`` names the embedding model whose vectors this KB stores; KBs of one space share
    ``query_embeddings``, one vector per searched query, which is empty when no semantic branch runs.
    ``title_alpha`` and ``field_alphas`` weight this KB's additional vector fields against the body vector.
    """

    kb_id: str
    embedding_space: str
    query_embeddings: tuple[list[float], ...]
    vector_fields: tuple[str, ...]
    title_alpha: float
    field_alphas: dict[str, float]
    denied_resource_ids: tuple[str, ...]
    text_search_config: TextSearchConfiguration = "english"


_VECTOR_COLUMNS = frozenset({"embedding", *(f"{field}_embedding" for field in KB_VECTOR_FIELDS)})


def _vector_column_weights(target: ChunkSearchTarget) -> dict[str, float]:
    """The blend weight of each vector column of one KB, renormalized to sum to 1.0 over its emitted terms.

    The body (``embedding``) weight is the clamped residual after the title/field budget that has a backing
    column, so a KB without additional vector fields scores by its plain body cosine.
    """
    title_alpha = max(0.0, target.title_alpha)
    has_title = title_alpha > 0.0 and "title" in target.vector_fields
    field_alphas = {
        field: max(0.0, alpha) for field, alpha in target.field_alphas.items() if field in target.vector_fields
    }
    raw = [("embedding", max(0.0, 1.0 - (title_alpha if has_title else 0.0) - sum(field_alphas.values())))]
    if has_title:
        raw.append(("title_embedding", title_alpha))
    raw.extend((f"{field}_embedding", alpha) for field, alpha in field_alphas.items())
    divisor = max(sum(weight for _, weight in raw), 1e-9)
    weights: dict[str, float] = {}
    for column, weight in raw:
        weights[column] = weights.get(column, 0.0) + (max(weight / divisor, 1e-9) if weight > 0.0 else 0.0)
    return weights


def _storage_query_embedding(kb_id: str, query_embedding: list[float]) -> list[float]:
    """Zero-extend a query vector to the storage width; a wider or empty vector is a typed search error."""
    try:
        return pad_to_storage_dimension(query_embedding, native_dimension=len(query_embedding))
    except EmbeddingDimensionError as exc:
        raise VectorDBError(
            message=f"Query embedding for KB {kb_id!r} cannot be searched: {exc}",
            db_type="pgvector",
            operation="search",
            details={"kb_id": kb_id, "got_dim": len(query_embedding)},
            retryable=False,
        ) from exc


class _SqlBinds:
    """Positional ``$N`` parameters of one statement, in the order its parts bind them."""

    def __init__(self) -> None:
        self.params: list[Any] = []
        self._bound: dict[str, str] = {}

    def bind(self, value: Any) -> str:
        self.params.append(value)
        return f"${len(self.params)}"

    def bind_once(self, name: str, value: Any) -> str:
        """Bind ``value`` the first time a statement part uses it; an unreferenced parameter has no type."""
        if name not in self._bound:
            self._bound[name] = self.bind(value)
        return self._bound[name]


def _chunk_access_filter(targets: list[ChunkSearchTarget], metadata_filters: dict | None, binds: _SqlBinds) -> str:
    """The WHERE predicate every probe shares: each target's KB and access denials, then the metadata filters."""
    targets_by_denial: dict[tuple[str, ...], list[str]] = {}
    for target in targets:
        targets_by_denial.setdefault(tuple(sorted(set(target.denied_resource_ids))), []).append(target.kb_id)
    access_terms = []
    for denied, kb_ids in targets_by_denial.items():
        term = f"kb_id = ANY({binds.bind(kb_ids)}::uuid[])"
        if denied:
            term += " AND " + managed_file_read_predicate(f"{binds.bind(list(denied))}::text[]")
        access_terms.append(f"({term})")
    filters = f"({' OR '.join(access_terms)})"
    meta_where, meta_params = compile_metadata_filters(metadata_filters, start_param=len(binds.params) + 1)
    if meta_where:
        binds.params.extend(meta_params)
        filters += f" AND {meta_where}"
    return filters


def _semantic_chunk_cte(
    name: str,
    space_targets: list[ChunkSearchTarget],
    query_index: int,
    *,
    weights: dict[str, dict[str, float]],
    filters: str,
    candidates: int,
    limit: int,
    field_probe_budget: int,
    binds: _SqlBinds,
) -> tuple[str, int]:
    """One embedding space's CTE and its probe count.

    ANN probes per weighted vector column take ``candidates`` rows each; the blended re-rank keeps the top ``limit``,
    so a semantic list is exactly as deep as a keyword list when fusion ranks them. The body ``embedding`` column is
    always probed; at most ``field_probe_budget`` other columns are, heaviest weight first.
    """
    kb_ids = [target.kb_id for target in space_targets]
    vector = _vec_to_literal(
        _storage_query_embedding(space_targets[0].kb_id, space_targets[0].query_embeddings[query_index])
    )
    vector_ph = f"{binds.bind(vector)}::vector"
    # Every probe compares only vectors of this embedding space; a chunk of another model is never ranked by distance.
    # A NULL model is a row the previous release wrote before it recorded one (until CQ-098's NOT NULL step ships); it
    # was written under its KB's model, so it stays in that KB's space.
    space_ph = binds.bind(space_targets[0].embedding_space)
    space_columns = ["embedding"] + sorted(
        {column for kb_id in kb_ids for column, weight in weights[kb_id].items() if weight > 0.0} - {"embedding"}
    )
    # Column names are interpolated into SQL, so only the fixed vector columns are accepted.
    unknown_columns = sorted(set(space_columns) - _VECTOR_COLUMNS)
    if unknown_columns:
        raise ValueError(f"Unknown vector columns {unknown_columns}")
    probe_kb_ids_by_column = {
        column: [
            kb_id
            for kb_id in kb_ids
            if column == "embedding" or weights[kb_id].get(column, 0.0) >= settings.PGVECTOR_FIELD_PROBE_MIN_WEIGHT
        ]
        for column in space_columns
    }
    field_columns = sorted(
        (column for column in space_columns if column != "embedding" and probe_kb_ids_by_column[column]),
        key=lambda column: (-max(weights[kb_id].get(column, 0.0) for kb_id in kb_ids), column),
    )
    probed_columns = ["embedding", *field_columns[:field_probe_budget]]
    probes = []
    for column in probed_columns:
        probe_kb_ids = probe_kb_ids_by_column[column]
        if probe_kb_ids:
            probes.append(
                f"(SELECT id FROM kb_documents WHERE kb_id = ANY({binds.bind(probe_kb_ids)}::uuid[]) "  # noqa: S608  # QRY-5[fixed-identifier]: columns checked against _VECTOR_COLUMNS; values are $N binds
                f"AND (embedding_model = {space_ph} OR embedding_model IS NULL) AND {filters} AND {column} IS NOT NULL "
                f"ORDER BY {column} <=> {vector_ph} LIMIT {binds.bind_once('candidates', candidates)})"
            )
    space_weights = (
        f"SELECT w.* FROM unnest({binds.bind(kb_ids)}::uuid[]"  # noqa: S608  # QRY-5[fixed-identifier]: columns checked against _VECTOR_COLUMNS; values are $N binds
        + "".join(
            f", {binds.bind([weights[kb_id].get(column, 0.0) for kb_id in kb_ids])}::float8[]"
            for column in space_columns
        )
        + f") AS w(kb_id, {', '.join(f'w_{column}' for column in space_columns)})"
    )
    similarity = " + ".join(f"w.w_{column} * COALESCE(1 - (t.{column} <=> {vector_ph}), 0)" for column in space_columns)
    cte = (
        f"{name} AS (SELECT t.id, ({similarity}) AS score FROM kb_documents AS t "  # noqa: S608  # QRY-5[fixed-identifier]: columns checked against _VECTOR_COLUMNS; values are $N binds
        f"JOIN ({space_weights}) AS w ON w.kb_id = t.kb_id "
        f"WHERE t.id = ANY(ARRAY(SELECT id FROM ({' UNION '.join(probes)}) AS cand)) "
        f"ORDER BY score DESC NULLS LAST, t.id ASC LIMIT {binds.bind_once('limit', limit)})"
    )
    return cte, len(probes)


def _keyword_chunk_cte(
    name: str, query: str, targets: list[ChunkSearchTarget], *, filters: str, limit: int, binds: _SqlBinds
) -> str:
    """One query's full-text CTE: a ``ts_rank_cd`` branch per text-search language, merged by score."""
    languages: dict[str, list[str]] = {}
    for target in targets:
        languages.setdefault(target.text_search_config, []).append(target.kb_id)
    keyword_branches = []
    for language, kb_ids in sorted(languages.items()):
        dictionary = f"{binds.bind('pg_catalog.' + language)}::regconfig"
        text_query = f"websearch_to_tsquery({dictionary}, {binds.bind(query.strip())})"
        vector = "content_tsvector" if language == "english" else "to_tsvector(text_search_config, content)"
        non_english = "" if language == "english" else " AND text_search_config <> 'pg_catalog.english'::regconfig"
        keyword_branches.append(
            f"(SELECT id, ts_rank_cd({vector}, {text_query}, 32) AS score FROM kb_documents "  # noqa: S608  # QRY-5[bind-placeholder]: literal SQL and $N binds; language is bound as regconfig
            f"WHERE {vector} @@ {text_query} AND text_search_config={dictionary}{non_english} "
            f"AND kb_id=ANY({binds.bind(kb_ids)}::uuid[]) AND {filters} "
            f"ORDER BY score DESC, id ASC LIMIT {binds.bind_once('limit', limit)})"
        )
    return (
        f"{name} AS (SELECT * FROM ({' UNION ALL '.join(keyword_branches)}) AS language_matches "  # noqa: S608  # QRY-5[bind-placeholder]: generated CTE names and $N binds
        f"ORDER BY score DESC, id ASC LIMIT {binds.bind_once('limit', limit)})"
    )


def _ranked_chunk_lists(
    rows: list[Any], lists: list[tuple[Literal["semantic", "keyword"], str]], threshold: float
) -> list[tuple[Literal["semantic", "keyword"], list[tuple[Document, float]]]]:
    """Split result rows into their ranked lists, dropping semantic scores under ``threshold``."""
    results: list[list[tuple[Document, float]]] = [[] for _ in lists]
    for row in rows:
        branch = lists[row["list_index"]][0]
        score = float(row["score"]) if row["score"] is not None else 0.0
        if branch == "semantic":
            if threshold > 0.0 and score < threshold:
                continue
            scores = {"source": "semantic", "semantic_score": score}
        else:
            scores = {"source": "keyword", "search_source": "keyword", "ts_rank_score": score, "fts_rank": score}
        metadata = chunk_metadata(row) | {"kb_id": str(row["kb_id"])} | scores
        results[row["list_index"]].append((Document(id=row["id"], content=row["content"], metadata=metadata), score))
    for ranked_list in results:
        ranked_list.sort(key=lambda item: (-item[1], item[0].id))
    return [(branch, ranked_list) for (branch, _), ranked_list in zip(lists, results, strict=True)]


async def search_chunks(
    targets: list[ChunkSearchTarget],
    *,
    queries: list[str],
    search_type: Literal["semantic", "keyword", "hybrid"],
    alpha: float,
    limit: int,
    threshold: float,
    metadata_filters: dict | None,
) -> list[tuple[Literal["semantic", "keyword"], list[tuple[Document, float]]]]:
    """Rank the chunks of every target KB for every query in one SQL statement.

    Returns ranked lists of ``(document, score)``, each sorted by score descending then chunk id: per query, one
    semantic list per embedding space and one keyword list. A semantic list scores its KBs' chunks by the blended
    cosine of the space's query vector over each KB's vector columns (``_vector_column_weights``); scores of
    different embedding models are never ranked against each other. ``threshold`` keeps only semantic scores at or
    above it. A keyword list ranks PostgreSQL full-text matches by
    ``ts_rank_cd``. ``alpha`` of 0 (hybrid) skips the semantic branch and 1 skips the keyword branch.

    Every KB of a tenant shares the ``kb_documents`` table and one HNSW index per vector column. Each semantic
    list takes its candidates from bare-distance ANN probes, one per vector column its KBs weight,
    run with ``hnsw.iterative_scan = relaxed_order`` so filtered probes keep walking the graph until they hold
    their candidate count; the outer query re-ranks the candidates by blended similarity. Access denials and
    metadata filters apply inside every probe, before its ``LIMIT``.
    """
    if search_type not in ("semantic", "keyword", "hybrid"):
        raise ValueError(f"Unsupported search_type {search_type!r}")
    if not targets:
        raise ValueError("search_chunks needs at least one target knowledge base")
    run_semantic = search_type == "semantic" or (search_type == "hybrid" and alpha != 0.0)
    run_keyword = search_type == "keyword" or (search_type == "hybrid" and alpha != 1.0)
    if run_semantic and any(len(target.query_embeddings) != len(queries) for target in targets):
        raise ValueError("Every target needs one query embedding per query for a semantic search")

    binds = _SqlBinds()
    filters = _chunk_access_filter(targets, metadata_filters, binds)

    candidates = max(limit * settings.PGVECTOR_SEMANTIC_OVERFETCH, settings.PGVECTOR_SEMANTIC_CANDIDATE_FLOOR)
    effective_ef = min(max(settings.PGVECTOR_HNSW_EF_SEARCH, candidates), settings.PGVECTOR_HNSW_EF_SEARCH_MAX)
    candidates = min(candidates, effective_ef)
    weights = {target.kb_id: _vector_column_weights(target) for target in targets}

    ctes: list[str] = []
    lists: list[tuple[Literal["semantic", "keyword"], str]] = []
    targets_by_space: dict[str, list[ChunkSearchTarget]] = {}
    for target in targets:
        targets_by_space.setdefault(target.embedding_space, []).append(target)
    # Every semantic list costs one body probe plus its field probes; spread what the probe cap leaves over the lists.
    semantic_lists = len(queries) * len(targets_by_space) if run_semantic else 0
    field_probe_budget = max(0, settings.PGVECTOR_MAX_SEARCH_PROBES // max(semantic_lists, 1) - 1)
    probe_count = 0
    for index, query in enumerate(queries):
        if run_semantic:
            # Cosine scores of different embedding models are not comparable, so each model's KBs form their own
            # ranked list; fusion merges the lists by rank.
            for space_index, space_targets in enumerate(targets_by_space.values()):
                name = f"semantic_{index}_{space_index}"
                cte, probes = _semantic_chunk_cte(
                    name,
                    space_targets,
                    index,
                    weights=weights,
                    filters=filters,
                    candidates=candidates,
                    limit=limit,
                    field_probe_budget=field_probe_budget,
                    binds=binds,
                )
                ctes.append(cte)
                probe_count += probes
                lists.append(("semantic", name))
        if run_keyword and query.strip():
            name = f"keyword_{index}"
            ctes.append(_keyword_chunk_cte(name, query, targets, filters=filters, limit=limit, binds=binds))
            lists.append(("keyword", name))
    if not lists:
        return []

    ranked = " UNION ALL ".join(
        f"SELECT {position} AS list_index, id, score FROM {name}"  # noqa: S608  # QRY-5[bind-placeholder]: generated CTE names and int positions
        for position, (_, name) in enumerate(lists)
    )
    sql = (
        f"WITH {', '.join(ctes)}, ranked AS ({ranked}) "  # noqa: S608  # QRY-5[bind-placeholder]: generated CTE names and $N binds
        "SELECT r.list_index, r.score, d.id, d.kb_id, d.content, d.chunk_metadata, d.document_id, d.chunk_index, "
        "d.source_file, d.s3_key FROM ranked AS r JOIN kb_documents AS d ON d.id = r.id"
    )
    if run_semantic:
        safe_histogram("knowledge.search.ann_probes", probe_count)
    # SET LOCAL lasts only for the explicit transaction, so the HNSW scan settings and the statement bound apply to
    # this query alone.
    async with tenant_asyncpg_connection() as conn, conn.transaction():
        await apply_profile_asyncpg(conn, TimeoutProfile.VECTOR_SEARCH)
        if run_semantic:
            await _require_iterative_index_scan(conn)
            # set_config(..., true) is SET LOCAL with bound values.
            await conn.execute(
                "SELECT set_config('hnsw.ef_search', $1, true), "
                "set_config('hnsw.iterative_scan', 'relaxed_order', true), "
                "set_config('hnsw.max_scan_tuples', $2, true)",
                str(effective_ef),
                str(settings.PGVECTOR_HNSW_MAX_SCAN_TUPLES),
            )
        rows = await conn.fetch(sql, *binds.params)

    return _ranked_chunk_lists(rows, lists, threshold)


async def fetch_chunk_embeddings(ids: list[str]) -> dict[str, list[float]]:
    """Fetch the stored body vectors of the chunks ``ids`` (of any KBs), keyed by chunk id."""
    if not ids:
        return {}
    async with tenant_asyncpg_connection() as conn:
        rows = await conn.fetch("SELECT id, embedding FROM kb_documents WHERE id = ANY($1::text[])", ids)
    embeddings: dict[str, list[float]] = {}
    for row in rows:
        raw_embedding = row["embedding"]
        if raw_embedding is None:
            continue
        parsed = json.loads(raw_embedding) if isinstance(raw_embedding, str) else list(raw_embedding)
        if not isinstance(parsed, list):
            raise ValueError(f"Stored embedding for chunk {row['id']!r} is not a list")
        embeddings[str(row["id"])] = [float(value) for value in parsed]
    return embeddings
