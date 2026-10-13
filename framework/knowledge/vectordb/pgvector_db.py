# pyright: reportCallIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false
"""
PGVector vector database implementation using shared hybrid search components.

This implementation integrates PostgreSQL with the pgvector extension as a
vector database backend, while reusing the HybridSearchMixin to provide
keyword search via PostgreSQL full-text search (FTS), result fusion, and
context-window features consistent with other backends.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import datetime
import json
import os
import re
from typing import Any, Literal
from urllib.parse import urlparse
import uuid

import asyncpg

from framework.database.base import asyncpg_pgbouncer_connect_args, db_pgbouncer_mode_enabled
from framework.database.connection import _build_tenant_database_url, get_current_tenant
from framework.knowledge.base import Document
from framework.knowledge.exceptions import IndexingError, VectorDBError
from framework.knowledge.kb_source_objects import validate_kb_source_object_key
from framework.knowledge.mixins import HybridSearchMixin
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

MISSING_CACHE_FINGERPRINT = "__missing_kb_cache_fingerprint__"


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


@dataclass(frozen=True)
class _PreparedDocumentChunkBatch:
    document_id: str
    records: list[tuple]
    title_updates: list[tuple[str, str]]
    additional_updates: dict[str, list[tuple[str, str]]]
    embedding_dim: int


_shared_pools: dict[str, asyncpg.Pool] = {}
_shared_pool_loops: dict[str, asyncio.AbstractEventLoop] = {}
_shared_pool_lock = asyncio.Lock()
_SHARED_POOL_MAX_SIZE = int(os.getenv("PGVECTOR_POOL_MAX_SIZE", "5"))


async def close_shared_pools(*, timeout_seconds: float = 10.0) -> None:
    """Drain process-owned vector pools after users stop; bound stuck borrowers."""
    async with _shared_pool_lock:
        pools = list(_shared_pools.values())
        try:
            async with asyncio.timeout(timeout_seconds):
                await asyncio.gather(*(pool.close() for pool in pools))
        finally:
            # Termination is synchronous and also handles a failed/cancelled drain.
            for pool in pools:
                pool.terminate()
            _shared_pools.clear()
            _shared_pool_loops.clear()


# HNSW query-time candidate-list size. Higher = better recall, slower scan.
# Applied via ``SET LOCAL hnsw.ef_search``; the effective value is raised to at
# least the per-probe candidate count so the graph traversal never silently
# caps the inner LIMIT below the number of candidates the re-rank needs.
_HNSW_EF_SEARCH = int(os.getenv("PGVECTOR_HNSW_EF_SEARCH", "200"))
# The ONE semantic candidate-amplification factor in the search stack.
# The full arithmetic for the retrieval tool's default ``limit=5``:
#   limit 5 -> per-KB top_k 10 (x2 multi-KB fusion headroom)
#            -> expanded_top_k 20 (x2 balanced-preset expansion)
#            -> per-probe LIMIT / returned pool 80 (x4 here, floor 64).
# ``_semantic_search`` both fetches and RETURNS this pool (not just top_k):
# the threshold gate runs upstream in ``hybrid_search`` on the returned rows,
# so the over-fetch is what lets post-threshold survivors still fill top_k.
_SEMANTIC_OVERFETCH = int(os.getenv("PGVECTOR_SEMANTIC_OVERFETCH", "4"))
# Floor for the candidate pool so tiny top_k values keep threshold headroom.
_SEMANTIC_CANDIDATE_FLOOR = int(os.getenv("PGVECTOR_SEMANTIC_CANDIDATE_FLOOR", "64"))
_HNSW_EF_SEARCH_MAX = int(os.getenv("PGVECTOR_HNSW_EF_SEARCH_MAX", "1000"))
# A title/field term gets its OWN index-eligible ANN probe (merged into the
# candidate set before the blended re-rank) once its renormalized blend weight
# reaches this fraction. Below it, the body probe alone supplies candidates —
# the term still contributes to the blended score, it just doesn't widen
# recall. This protects high-title/low-body chunks that the body-only prefilter
# would otherwise drop before the blended score could rank them top-k.
_FIELD_PROBE_MIN_WEIGHT = float(os.getenv("PGVECTOR_FIELD_PROBE_MIN_WEIGHT", "0.15"))
_VALID_SQL_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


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


class PGVectorDB(HybridSearchMixin):
    """
    PostgreSQL + pgvector implementation with shared hybrid search behavior.
    """

    def __init__(
        self,
        dsn: str | None = None,
        table_name: str = "kb_documents",
        kb_id: str | None = None,
        embedding_dim: int | None = None,
        additional_vector_fields: list[str] | None = None,
    ):
        super().__init__()
        # No DATABASE_URL fallback — that would silently downgrade tenant
        # isolation. Caller passes an explicit dsn (tests/admin) or we
        # build one from the current tenant context.
        if dsn:
            self._dsn = dsn
        else:
            tenant = get_current_tenant()
            if not tenant:
                raise ValueError(
                    "PGVectorDB requires a tenant context (call set_current_tenant) "
                    "or an explicit dsn. Silent fallback to DATABASE_URL has been "
                    "removed because it can leak data across tenants."
                )
            tenant_dsn = _build_tenant_database_url(tenant)
            # asyncpg requires postgresql:// (not postgresql+asyncpg://)
            self._dsn = tenant_dsn.replace("postgresql+asyncpg://", "postgresql://")

        # table_name + additional_vector_fields are interpolated directly
        # into SQL (asyncpg can't parameterise identifiers); restrict to
        # plain identifiers to remove the injection surface.
        if not isinstance(table_name, str) or not _VALID_SQL_IDENTIFIER_RE.fullmatch(table_name):
            raise ValueError(
                f"Invalid table_name {table_name!r}: must be a valid SQL identifier "
                "(letters, digits, underscore; cannot start with a digit)"
            )
        resolved_fields = list(additional_vector_fields or [])
        for field in resolved_fields:
            if not isinstance(field, str) or not _VALID_SQL_IDENTIFIER_RE.fullmatch(field):
                raise ValueError(
                    f"Invalid additional_vector_field {field!r}: must be a valid SQL "
                    "identifier (letters, digits, underscore; cannot start with a digit)"
                )
        self._pool: asyncpg.Pool | None = None
        self.table_name = table_name
        self.kb_id = kb_id
        self.embedding_dim = embedding_dim  # optional hint to create vector column
        self.additional_vector_fields = resolved_fields
        # Cached on first search so query dim mismatches surface as
        # actionable errors rather than pgvector's cryptic "expected N
        # dimensions, not M".
        self._cached_kb_dim: int | None = None
        # Sticky flag — set when embedding_dim column is missing on a
        # pre-migration DB so _check_query_dim short-circuits. Cleared
        # implicitly when add_document_chunks writes a fresh _cached_kb_dim.
        self._dim_check_disabled: bool = False

    async def _ensure_pool(self):
        current_loop = asyncio.get_running_loop()
        dsn = self._dsn
        cached = _shared_pools.get(dsn)
        cached_loop = _shared_pool_loops.get(dsn)

        if cached is not None and cached_loop is current_loop:
            self._pool = cached
            return

        async with _shared_pool_lock:
            cached = _shared_pools.get(dsn)
            cached_loop = _shared_pool_loops.get(dsn)
            if cached is not None and cached_loop is current_loop:
                self._pool = cached
                return

            if cached is not None and cached_loop is not None and cached_loop.is_closed():
                # Nothing can be awaited on a closed loop; drop its sockets and start over.
                with contextlib.suppress(Exception):
                    cached.terminate()
                _shared_pools.pop(dsn, None)
                _shared_pool_loops.pop(dsn, None)
                cached = None

            if cached is not None:
                raise RuntimeError(
                    "Shared PGVector pool belongs to another event loop; "
                    "close shared pools on their owner loop before restarting"
                )

            pool = await asyncpg.create_pool(
                dsn=dsn,
                min_size=1,
                max_size=_SHARED_POOL_MAX_SIZE,
                **asyncpg_pgbouncer_connect_args(db_pgbouncer_mode_enabled()),
            )
            _shared_pools[dsn] = pool
            _shared_pool_loops[dsn] = current_loop
            self._pool = pool

    @staticmethod
    def _parse_row_metadata(row: dict, *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        """Parse chunk_metadata from a DB row into a plain dict.

        Handles JSONB (dict or str), flattens nested 'custom' key, and merges
        authoritative column values (document_id, chunk_index, source_file, s3_key).
        """
        md_raw = row.get("chunk_metadata") or row.get("metadata") or {}
        if isinstance(md_raw, str):
            try:
                md = json.loads(md_raw)
            except (json.JSONDecodeError, TypeError):
                md = {}
        else:
            md = md_raw if isinstance(md_raw, dict) else {}

        # Flatten legacy nested custom dict
        if isinstance(md.get("custom"), dict):
            md = {**md, **md.pop("custom")}

        # Authoritative columns override metadata values
        for col in ("document_id", "chunk_index", "source_file", "s3_key"):
            if col == "s3_key" and col in row and row[col] is None:
                md.pop(col, None)
            elif col in row and row[col] is not None:
                md[col] = row[col]

        if extra:
            md.update(extra)

        return md

    async def _bootstrap(self):
        # API verified: asyncpg v0.27+, pgvector extension
        await self._ensure_pool()
        async with self._pool.acquire() as conn:
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector;")

            vec_dim_clause = f"({self.embedding_dim})" if self.embedding_dim else ""
            await conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self.table_name} (
                    id TEXT PRIMARY KEY,
                    kb_id TEXT,
                    document_id TEXT,
                    chunk_index INTEGER,
                    source_file TEXT,
                    s3_key TEXT,
                    file_hash TEXT,
                    content TEXT,
                    chunk_metadata JSONB,
                    embedding VECTOR{vec_dim_clause},
                    embedding_dim INTEGER,
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW(),
                    file_modified_at TIMESTAMPTZ,
                    s3_etag TEXT,
                    content_tsvector TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', COALESCE(content, ''))) STORED
                );
                """
            )

            # CREATE TABLE IF NOT EXISTS skips the embedding_dim column on
            # tables provisioned before the column was added. Migration
            # 0026 covers prod via Alembic; this catch-up ALTER keeps
            # tenants provisioned without Alembic (test harnesses, older
            # tenants) compatible.
            await conn.execute(f"ALTER TABLE {self.table_name} ADD COLUMN IF NOT EXISTS embedding_dim INTEGER;")

            # Alembic owns equivalent lookup coverage for the canonical
            # kb_documents table. Keep these bootstrap indexes for
            # standalone/custom tables, which do not inherit that schema.
            if self.table_name != "kb_documents":
                await conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_kb ON {self.table_name}(kb_id);")
                await conn.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_doc_idx "
                    f"ON {self.table_name}(kb_id, document_id, chunk_index);"
                )

            await conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_src_idx "
                f"ON {self.table_name}(kb_id, source_file, chunk_index);"
            )
            await conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_meta "
                f"ON {self.table_name} USING GIN (chunk_metadata);"
            )
            await conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_fts "
                f"ON {self.table_name} USING GIN (content_tsvector);"
            )

            # Create vector index for ANN search
            await self._create_vector_index(conn)

            # Create additional vector columns for configured fields
            for field in set(self.additional_vector_fields):
                col = f"{field}_embedding"
                await conn.execute(
                    f"ALTER TABLE {self.table_name} ADD COLUMN IF NOT EXISTS {col} VECTOR{vec_dim_clause};"
                )
                await conn.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_{field}_hnsw "
                    f"ON {self.table_name} USING hnsw ({col} vector_cosine_ops) "
                    f"WITH (m = 24, ef_construction = 200);"
                )

    async def _create_vector_index(self, conn) -> None:
        """Create HNSW vector index for ANN search."""
        index_name = f"idx_{self.table_name}_emb_hnsw"

        await conn.execute(f"""
            CREATE INDEX IF NOT EXISTS {index_name}
            ON {self.table_name}
            USING hnsw (embedding vector_cosine_ops)
            WITH (m = 24, ef_construction = 200);
        """)

    async def fetch_chunk_page(
        self,
        *,
        page: int,
        page_size: int,
        source_file: str | None = None,
        denied_resource_ids: list[str] | None = None,
    ) -> tuple[int, list[Document]]:
        """One page of this KB's chunks ordered by (source_file, chunk_number, id).

        Returns ``(total_count, documents)``. ``source_file`` is the exact
        persisted source identity, not a basename or pattern.
        """
        # Cast to UUID since migration creates kb_id as UUID type but PGVectorDB passes string
        where_sql = "kb_id = $1::uuid"
        params: list[Any] = [self.kb_id]
        if source_file:
            params.append(source_file)
            where_sql += f" AND COALESCE(source_file, chunk_metadata->>'source_file') = ${len(params)}"
        if denied_resource_ids:
            params.append(sorted(set(denied_resource_ids)))
            denied_param = f"${len(params)}::text[]"
            where_sql += (
                f" AND COALESCE(document_id, chunk_metadata->>'document_id', '') <> ALL({denied_param})"
                f" AND COALESCE(source_file, chunk_metadata->>'source_file', '') <> ALL({denied_param})"
                f" AND COALESCE(chunk_metadata->>'filename', '') <> ALL({denied_param})"
            )
        order_sql = (
            "COALESCE(chunk_metadata->>'source_file', ''), "
            "CASE WHEN (chunk_metadata->>'chunk_number') ~ '^[0-9]+$' "
            "THEN (chunk_metadata->>'chunk_number')::int ELSE 0 END, "
            "id"
        )
        page_sql = (
            f"SELECT id, content, chunk_metadata, document_id, chunk_index, source_file, s3_key "
            f"FROM {self.table_name} WHERE {where_sql} "
            f"ORDER BY {order_sql} LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}"
        )
        await self._ensure_pool()
        async with self._pool.acquire() as conn:
            total_count = await conn.fetchval(f"SELECT COUNT(*) FROM {self.table_name} WHERE {where_sql}", *params)
            rows = await conn.fetch(page_sql, *params, page_size, (page - 1) * page_size)
        return total_count, [
            Document(id=r["id"], content=r["content"], metadata=self._parse_row_metadata(r)) for r in rows
        ]

    async def fetch_document_chunks(self, document_id: str) -> list[Document]:
        """
        Fetch all chunks for a given logical document (document_id), ordered by chunk_index.
        """
        await self._ensure_pool()
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT id, content, chunk_metadata, source_file, document_id, chunk_index, s3_key
                FROM {self.table_name}
                WHERE kb_id = $1 AND document_id = $2
                ORDER BY chunk_index ASC
                """,
                self.kb_id,
                document_id,
            )
        return [Document(id=r["id"], content=r["content"], metadata=self._parse_row_metadata(r)) for r in rows]

    async def fetch_neighbor_chunks_batch(
        self,
        requests: list[tuple[str, int, int]],
    ) -> dict[str, list[Document]]:
        """Fetch neighbor chunks for multiple (document_id, center, window) in one round-trip."""
        fetched = await fetch_neighbor_chunks_across_kbs([(self, *request) for request in requests])
        return {document_id: chunks for (_kb_id, document_id), chunks in fetched.items()}

    async def fetch_neighbors_by_chunk_id(self, chunk_id: str, window: int) -> list[Document]:
        """
        Deterministic neighbor fetch using the chunk id pattern '<prefix>_<index>'.
        Computes neighbor ids and fetches them in a single query.
        """
        # Parse prefix and center index
        center_index = None
        ids: list[str] = []
        if ":" in chunk_id:
            # New canonical format: {kb_id}:{document_uuid}:{chunk_index}
            try:
                kb_part, doc_uuid, idx_str = chunk_id.rsplit(":", 2)
                center_index = int(idx_str)
                base_prefix = f"{kb_part}:{doc_uuid}"
                ids = [f"{base_prefix}:{i}" for i in range(max(center_index - window, 0), center_index + window + 1)]
            except (ValueError, IndexError):
                ids = []
        elif "_" in chunk_id:
            # Legacy underscore format: <prefix>_<index>
            try:
                prefix, idx_str = chunk_id.rsplit("_", 1)
                center_index = int(idx_str)
                ids = [f"{prefix}_{i}" for i in range(max(center_index - window, 0), center_index + window + 1)]
            except (ValueError, IndexError):
                ids = []
        else:
            ids = []
        if not ids:
            return []
        await self._ensure_pool()
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT id, content, chunk_metadata, s3_key
                FROM {self.table_name}
                WHERE kb_id = $1 AND id = ANY($2::text[])
                """,
                self.kb_id,
                ids,
            )
        # Preserve input order by index
        index_map = {idv: i for i, idv in enumerate(ids)}
        docs = []
        for r in sorted(rows, key=lambda rr: index_map.get(rr["id"], 10**9)):
            md = self._parse_row_metadata(r)
            # Parse chunk_index from canonical id suffix if not in metadata
            if "chunk_index" not in md:
                with contextlib.suppress(ValueError, IndexError):
                    md["chunk_index"] = int(r["id"].rsplit(":" if ":" in r["id"] else "_", 1)[1])
            docs.append(Document(id=r["id"], content=r["content"], metadata=md))
        return docs

    async def add_documents(
        self,
        documents: list[Document],
        embeddings: list[list[float]],
        title_embeddings: list[list[float] | None] | None = None,
        additional_field_embeddings: dict[str, list[list[float] | None]] | None = None,
    ):
        if not documents:
            return
        if len(documents) != len(embeddings):
            raise IndexingError(
                message="Document and embedding count mismatch",
                document_count=len(documents),
                details={},
            )

        # Every embedding for this batch must be the same length — pgvector
        # rejects mixed-dim batches and a divergent row would silently break
        # search. Matches the guard in add_document_chunks.
        embedding_dim = len(embeddings[0])
        if any(len(emb) != embedding_dim for emb in embeddings):
            raise IndexingError(
                message="Inconsistent embedding dimensions within a single ingestion batch",
                document_count=len(embeddings),
                details={"first_dim": embedding_dim},
            )

        # Build canonical ID mapping for all documents
        canonical_ids = []
        records = []
        for _i, (doc, emb) in enumerate(zip(documents, embeddings, strict=False)):
            md = doc.metadata or {}
            # Normalize metadata to a JSON-serializable dict
            # Prefer flattened mapping so custom fields are top-level for metadata filtering.
            if hasattr(md, "_to_mapping"):
                md = md._to_mapping()
            elif hasattr(md, "model_dump"):
                md = md.model_dump()
            elif not isinstance(md, dict):
                md = dict(md)

            def _json_default(o):
                if isinstance(o, (datetime.datetime, datetime.date)):
                    return o.isoformat()
                if isinstance(o, set):
                    return list(o)
                # Last resort: string cast to avoid failures
                return str(o)

            # Convert embedding list to pgvector literal string, to avoid driver codec issues
            emb_vec = _vec_to_literal(emb)
            # Canonicalize identity: prefer metadata document_uuid + chunk_index; else derive
            # Expect document_uuid and chunk_index in metadata (set during chunking)
            doc_uuid = md.get("document_uuid")
            chunk_idx = md.get("chunk_index")

            if doc_uuid is None or chunk_idx is None:
                raise ValueError(
                    f"Document missing required metadata fields. "
                    f"document_uuid={doc_uuid}, chunk_index={chunk_idx}, doc_id={doc.id}"
                )

            canonical_id = f"{self.kb_id}:{doc_uuid}:{int(chunk_idx)}"
            canonical_ids.append(canonical_id)
            records.append(
                (
                    canonical_id,
                    self.kb_id,
                    doc.content,
                    json.dumps(md, default=_json_default),
                    emb_vec,
                    embedding_dim,
                )
            )

        await self._bootstrap()

        # Upsert + per-field UPDATEs share one transaction so the row's
        # main embedding and title/field embeddings stay aligned. Without
        # this, a mid-ingest failure could leave new content paired with
        # stale field vectors.
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.executemany(
                f"""
                INSERT INTO {self.table_name} (id, kb_id, content, chunk_metadata, embedding, embedding_dim)
                VALUES ($1, $2, $3, $4::jsonb, $5::vector, $6)
                ON CONFLICT (id) DO UPDATE SET
                    kb_id = EXCLUDED.kb_id,
                    content = EXCLUDED.content,
                    chunk_metadata = EXCLUDED.chunk_metadata,
                    embedding = EXCLUDED.embedding,
                    embedding_dim = EXCLUDED.embedding_dim
                ;
                """,
                records,
            )

            # Update optional title embedding column if present/configured
            if title_embeddings is not None and any(
                f in self.additional_vector_fields for f in ["title", "section_title"]
            ):
                col = (
                    "title_embedding"
                    if "title" in self.additional_vector_fields
                    else ("section_title_embedding" if "section_title" in self.additional_vector_fields else None)
                )
                if col:
                    updates = []
                    for i, emb in enumerate(title_embeddings):
                        if emb is not None:
                            updates.append((canonical_ids[i], _vec_to_literal(emb)))
                    if updates:
                        await conn.executemany(
                            f"UPDATE {self.table_name} SET {col} = $2::vector WHERE id = $1;",
                            updates,
                        )

            # Update generic additional field embeddings
            if additional_field_embeddings:
                for field, embs in additional_field_embeddings.items():
                    if field not in self.additional_vector_fields:
                        continue
                    col = f"{field}_embedding"
                    updates = []
                    for i, emb in enumerate(embs):
                        if emb is not None:
                            updates.append((canonical_ids[i], _vec_to_literal(emb)))
                    if updates:
                        await conn.executemany(
                            f"UPDATE {self.table_name} SET {col} = $2::vector WHERE id = $1;",
                            updates,
                        )

        # Refresh the cache + re-enable dim validation. Mirrors the
        # parity update at the end of add_document_chunks; without this,
        # a KB that swaps embedding models would keep rejecting legitimate
        # queries against the stale cached dim.
        self._cached_kb_dim = embedding_dim
        self._dim_check_disabled = False

    # Incremental update methods for document-level operations
    def _prepare_document_chunk_batch(self, batch: DocumentChunkBatch) -> _PreparedDocumentChunkBatch:
        if not batch.chunks or not batch.embeddings:
            raise ValueError("Document chunk batches must contain chunks and embeddings")
        if len(batch.chunks) != len(batch.embeddings):
            raise ValueError(f"Chunks ({len(batch.chunks)}) and embeddings ({len(batch.embeddings)}) count mismatch")
        if not batch.document_id:
            raise ValueError("document_id is required")
        if not batch.source_file:
            raise ValueError("source_file is required")
        if not isinstance(batch.s3_key, str) or not batch.s3_key or batch.s3_key != batch.s3_key.strip():
            raise ValueError("s3_key must be a non-empty, trimmed string")
        if not self.kb_id:
            raise ValueError("kb_id is required for document ingestion (got None)")
        # Refuse fabricated or cross-KB keys at the write boundary so a caller
        # cannot persist a source object outside this database's KB prefix.
        validate_kb_source_object_key(batch.s3_key, kb_id=self.kb_id)

        embedding_dim = len(batch.embeddings[0])
        if any(len(embedding) != embedding_dim for embedding in batch.embeddings):
            raise IndexingError(
                message="Inconsistent embedding dimensions within a single ingestion batch",
                document_count=len(batch.embeddings),
                details={"first_dim": embedding_dim, "document_id": batch.document_id},
            )

        document_uuid = _document_uuid_for_source(
            kb_id=self.kb_id,
            source_file=batch.source_file,
            document_id=batch.document_id,
            chunks=batch.chunks,
        )
        records: list[tuple] = []
        title_updates: list[tuple[str, str]] = []
        additional_updates: dict[str, list[tuple[str, str]]] = {}

        for index, (chunk, embedding) in enumerate(zip(batch.chunks, batch.embeddings, strict=True)):
            md = chunk.metadata or {}
            if hasattr(md, "model_dump"):
                md = md.model_dump()
            elif not isinstance(md, dict):
                md = dict(md)
            md["document_id"] = batch.document_id
            md["chunk_index"] = index
            chunk_source_file = md.get("source_file") or batch.source_file or batch.document_id
            canonical_id = f"{self.kb_id}:{document_uuid}:{index}"
            records.append(
                (
                    canonical_id,
                    self.kb_id,
                    batch.document_id,
                    index,
                    chunk.content,
                    json.dumps(md),
                    chunk_source_file,
                    batch.s3_key,
                    batch.file_hash,
                    _vec_to_literal(embedding),
                    embedding_dim,
                )
            )

            if batch.title_embeddings is not None and index < len(batch.title_embeddings):
                title_embedding = batch.title_embeddings[index]
                if title_embedding is not None:
                    title_updates.append((canonical_id, _vec_to_literal(title_embedding)))

            if batch.additional_field_embeddings:
                for field, embeddings in batch.additional_field_embeddings.items():
                    if index >= len(embeddings) or embeddings[index] is None:
                        continue
                    additional_updates.setdefault(field, []).append((canonical_id, _vec_to_literal(embeddings[index])))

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
            title_updates=title_updates,
            additional_updates=additional_updates,
            embedding_dim=embedding_dim,
        )

    async def _insert_prepared_document_chunk_batch(
        self,
        conn: Any,
        batch: _PreparedDocumentChunkBatch,
        existing_created_at: dict[str, Any],
    ) -> None:
        records_with_timestamp = [(*record, existing_created_at.get(record[0])) for record in batch.records]
        await conn.executemany(
            f"""
            INSERT INTO {self.table_name}
            (id, kb_id, document_id, chunk_index, content, chunk_metadata,
             source_file, s3_key, file_hash, embedding, embedding_dim, created_at)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9, $10::vector, $11,
                    COALESCE($12, NOW()))
            """,
            records_with_timestamp,
        )

        if batch.title_updates:
            title_column = (
                "title_embedding"
                if "title" in self.additional_vector_fields
                else ("section_title_embedding" if "section_title" in self.additional_vector_fields else None)
            )
            if title_column:
                await conn.executemany(
                    f"UPDATE {self.table_name} SET {title_column} = $2::vector WHERE id = $1;",
                    batch.title_updates,
                )

        for field, updates in batch.additional_updates.items():
            if field not in self.additional_vector_fields or not updates:
                continue
            await conn.executemany(
                f"UPDATE {self.table_name} SET {field}_embedding = $2::vector WHERE id = $1;",
                updates,
            )

    async def _write_document_chunk_batches(
        self,
        batches: list[_PreparedDocumentChunkBatch],
        *,
        replace_all: bool,
    ) -> int:
        if not self.kb_id:
            raise ValueError("kb_id is required for document ingestion (got None)")
        await self._bootstrap()

        async with self._pool.acquire() as conn, conn.transaction():
            existing_created_at: dict[str, Any] = {}
            deleted_count = 0
            if replace_all:
                existing_rows = await conn.fetch(
                    f"SELECT id, created_at FROM {self.table_name} WHERE kb_id = $1",
                    self.kb_id,
                )
                existing_created_at = {row["id"]: row["created_at"] for row in existing_rows}
                delete_result = await conn.execute(f"DELETE FROM {self.table_name} WHERE kb_id = $1", self.kb_id)
                deleted_count = _parse_command_tag_count(delete_result, "DELETE")

            for batch in batches:
                if not replace_all:
                    existing_rows = await conn.fetch(
                        f"SELECT id, created_at FROM {self.table_name} WHERE kb_id = $1 AND document_id = $2",
                        self.kb_id,
                        batch.document_id,
                    )
                    existing_created_at = {row["id"]: row["created_at"] for row in existing_rows}
                    await conn.execute(
                        f"DELETE FROM {self.table_name} WHERE kb_id = $1 AND document_id = $2",
                        self.kb_id,
                        batch.document_id,
                    )
                await self._insert_prepared_document_chunk_batch(conn, batch, existing_created_at)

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
    ) -> None:
        """Add or replace one document's chunks in a single transaction."""
        if not chunks or not embeddings:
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
            )
        )
        await self._write_document_chunk_batches([batch], replace_all=False)
        self._cached_kb_dim = batch.embedding_dim
        self._dim_check_disabled = False
        logger.info(f"Added {len(chunks)} chunks for document '{document_id}' to KB '{self.kb_id}'")

    async def replace_all_document_chunks(self, batches: list[DocumentChunkBatch]) -> int:
        """Atomically replace every chunk in this KB with a rebuilt index."""
        if not batches:
            raise ValueError("At least one document batch is required for an atomic rebuild")
        prepared_batches = [self._prepare_document_chunk_batch(batch) for batch in batches]
        deleted_count = await self._write_document_chunk_batches(prepared_batches, replace_all=True)
        self._cached_kb_dim = prepared_batches[0].embedding_dim
        self._dim_check_disabled = False
        return deleted_count

    async def delete_document_chunks(self, document_id: str) -> int:
        """
        Delete all chunks for a specific document.

        Args:
            document_id: Document identifier

        Returns:
            Number of chunks deleted
        """
        await self._ensure_pool()

        async with self._pool.acquire() as conn:
            result = await conn.execute(
                f"DELETE FROM {self.table_name} WHERE kb_id = $1 AND document_id = $2", self.kb_id, document_id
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
        await self._ensure_pool()

        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT
                    file_hash,
                    s3_key,
                    source_file,
                    file_modified_at,
                    s3_etag,
                    COUNT(*) as chunk_count,
                    MIN(created_at) as created_at,
                    MAX(updated_at) as updated_at
                FROM {self.table_name}
                WHERE kb_id = $1 AND document_id = $2
                GROUP BY file_hash, s3_key, source_file, file_modified_at, s3_etag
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
                "file_modified_at": row["file_modified_at"],
                "s3_etag": row["s3_etag"],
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
        await self._ensure_pool()

        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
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
                    SUM(OCTET_LENGTH(COALESCE(content, '')))::BIGINT as indexed_size_bytes,
                    MAX(NULLIF(chunk_metadata->>'source_type', '')) as source_type,
                    MAX(NULLIF(chunk_metadata->>'content_type', '')) as content_type,
                    MIN(created_at) as created_at,
                    MAX(updated_at) as updated_at
                FROM {self.table_name}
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

    async def update_document_metadata(self, document_id: str, metadata: dict[str, Any]) -> int:
        """
        Update metadata for all chunks of a document without reprocessing.

        Merges new metadata with existing (doesn't overwrite entirely).
        Useful for post-processing enrichment like adding categories, tags, sentiment.

        Args:
            document_id: Document identifier
            metadata: New metadata to merge (e.g., {"category": "support", "priority": "high"})

        Returns:
            Number of chunks updated

        Example:
            # Add category after initial ingestion
            updated = await kb.vector_db.update_document_metadata(
                "customer_guide",
                {"category": "support", "urgency": "high"}
            )
        """
        await self._ensure_pool()

        import json

        async with self._pool.acquire() as conn:
            # Merge new metadata with existing using JSONB || operator
            # AsyncPG expects JSON as string for JSONB type
            metadata_json = json.dumps(metadata)

            result = await conn.execute(
                f"""
                UPDATE {self.table_name}
                SET chunk_metadata = COALESCE(chunk_metadata, '{{}}'::jsonb) || $1::jsonb,
                    updated_at = CURRENT_TIMESTAMP
                WHERE kb_id = $2 AND document_id = $3
                """,
                metadata_json,
                self.kb_id,
                document_id,
            )

            updated_count = _parse_command_tag_count(result, "UPDATE")

        logger.info(f"Updated metadata for {updated_count} chunks in document '{document_id}'")
        return updated_count

    async def delete_by_metadata(self, metadata_filter: dict[str, Any]) -> int:
        """
        Delete all chunks matching a metadata filter.

        Useful for bulk cleanup operations (e.g., remove all test documents,
        delete all chunks with certain category).

        Args:
            metadata_filter: Metadata to match (e.g., {"category": "test"})

        Returns:
            Number of chunks deleted

        Example:
            # Remove all test documents
            deleted = await kb.vector_db.delete_by_metadata({"test": True})

            # Remove old documents
            deleted = await kb.vector_db.delete_by_metadata({"year": "2020"})
        """
        await self._ensure_pool()

        import json

        async with self._pool.acquire() as conn:
            # Use JSONB @> operator (contains)
            # AsyncPG expects JSON as string for JSONB type
            filter_json = json.dumps(metadata_filter)

            result = await conn.execute(
                f"""
                DELETE FROM {self.table_name}
                WHERE kb_id = $1 AND chunk_metadata @> $2::jsonb
                """,
                self.kb_id,
                filter_json,
            )

            deleted_count = _parse_command_tag_count(result, "DELETE")

        logger.info(f"Deleted {deleted_count} chunks matching metadata filter")

        return deleted_count

    async def _semantic_search(
        self,
        query_embedding: list[float],
        top_k: int,
        metadata_filters: dict | None = None,
        title_alpha: float | None = None,
        field_alphas: dict[str, float] | None = None,
        query_title_embedding: list[float] | None = None,
        query_field_embeddings: dict[str, list[float]] | None = None,
        ef_search: int = _HNSW_EF_SEARCH,
    ) -> list[tuple[Document, float]]:
        """
        Return the blended-cosine candidate pool for ``top_k`` requested results.

        The returned list holds up to ``max(top_k * _SEMANTIC_OVERFETCH,
        _SEMANTIC_CANDIDATE_FLOOR)`` rows — the caller (``hybrid_search``)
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
          ``hybrid_search`` and runs on this score after optional freshness
          decay and before RRF fusion.

        Candidates come from index-eligible ANN probes (bare
        ``col <=> $vec`` ORDER BY, satisfiable by the HNSW
        ``vector_cosine_ops`` indexes): always the body probe, plus one probe
        per title/field term whose renormalized weight is significant. Their PK
        sets are unioned and the blended re-rank runs over only that superset,
        so the planner never degrades to a full scan + in-memory sort and a
        high-title / low-body chunk the body probe alone would miss is still
        recalled (the field probe surfaces it before the blended re-rank).
        """
        await self._ensure_pool()

        # Push every filter into the DB so selectivity is applied BEFORE each
        # probe's ``LIMIT`` cut — otherwise a selective metadata filter against
        # the top vector matches can silently return zero rows even when
        # matching documents exist further down the ranking.
        params: list[Any] = []
        where_parts: list[str] = []
        if self.kb_id:
            params.append(self.kb_id)
            where_parts.append(f"kb_id = ${len(params)}")
        meta_where, meta_params = self._compile_filters(metadata_filters, start_param=len(params) + 1)
        if meta_where:
            where_parts.append(meta_where)
            params.extend(meta_params)
        where_clause = " AND ".join(where_parts)

        local_title_alpha = max(0.0, float(title_alpha) if title_alpha is not None else 0.0)
        local_field_alphas = {
            f: max(0.0, float(a)) for f, a in (field_alphas or {}).items() if f in self.additional_vector_fields
        }
        has_title = local_title_alpha > 0.0 and (
            "title" in self.additional_vector_fields or "section_title" in self.additional_vector_fields
        )

        def _field_col(field: str) -> str:
            if field in ("title", "section_title"):
                return "title_embedding" if field == "title" else "section_title_embedding"
            return f"{field}_embedding"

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
            title_col = "title_embedding" if "title" in self.additional_vector_fields else "section_title_embedding"
            title_ph = _bind_vec(query_title_embedding or query_embedding)
            blend_terms.append(
                f"COALESCE((1 - (t.{title_col} <=> {title_ph})), 0) * {_bind_weight(norm_weights['title'])}"
            )
            if norm_weights["title"] >= _FIELD_PROBE_MIN_WEIGHT:
                probes.append((title_col, title_ph))

        for field in local_field_alphas:
            col = _field_col(field)
            field_ph = _bind_vec((query_field_embeddings or {}).get(field) or query_embedding)
            w_name = f"field:{field}"
            blend_terms.append(f"COALESCE((1 - (t.{col} <=> {field_ph})), 0) * {_bind_weight(norm_weights[w_name])}")
            if norm_weights[w_name] >= _FIELD_PROBE_MIN_WEIGHT and col not in {c for c, _ in probes}:
                probes.append((col, field_ph))

        # The blended re-rank runs over the union of PK candidate sets, so the
        # effective ef_search must be at least the per-probe candidate count or
        # the HNSW graph traversal silently caps each probe below ``cand``.
        # ef_search is itself bounded by _HNSW_EF_SEARCH_MAX, so the per-probe
        # ``LIMIT`` is clamped to that same ceiling — asking for more candidates
        # than the graph traversal can surface would silently truncate.
        cand = max(top_k * _SEMANTIC_OVERFETCH, _SEMANTIC_CANDIDATE_FLOOR)
        effective_ef = min(max(int(ef_search), cand), _HNSW_EF_SEARCH_MAX)
        cand = min(cand, effective_ef)
        bind_params.append(cand)
        cand_ph = f"${len(bind_params)}"

        # Body probe is always present; field probes are unioned in. Each branch
        # is independently HNSW-eligible (bare ``col <=> $vec`` ORDER BY) and
        # restricted to the same filters; ``id`` is the PK so the union of PK
        # sets is the exact candidate superset for the blended re-rank.
        body_where_parts = [where_clause, "embedding IS NOT NULL"] if where_clause else ["embedding IS NOT NULL"]
        body_probe_where = f"WHERE {' AND '.join(body_where_parts)} "
        union_branches = [
            f"(SELECT id FROM {self.table_name} {body_probe_where}ORDER BY embedding <=> {body_vec_ph} LIMIT {cand_ph})"
        ]
        for col, vec_ph in probes:
            col_filter = f"WHERE {where_clause} AND {col} IS NOT NULL " if where_clause else f"WHERE {col} IS NOT NULL "
            union_branches.append(
                f"(SELECT id FROM {self.table_name} {col_filter}ORDER BY {col} <=> {vec_ph} LIMIT {cand_ph})"
            )
        cand_union = " UNION ".join(union_branches)

        # The outer LIMIT reuses ``cand``: the whole candidate pool is
        # returned — the caller's threshold gate + final top_k cut run on it
        # (see method docstring).
        blended_expr = " + ".join(blend_terms)
        sql_final = (
            f"SELECT t.id, t.content, t.chunk_metadata, t.document_id, t.chunk_index, t.source_file, t.s3_key, "
            f"({blended_expr}) AS similarity "
            f"FROM {self.table_name} AS t "
            f"WHERE t.id = ANY(ARRAY(SELECT id FROM ({cand_union}) AS cand)) "
            f"ORDER BY similarity DESC NULLS LAST, t.id ASC LIMIT {cand_ph}"
        )

        results: list[tuple[Document, float]] = []
        async with self._pool.acquire() as conn:
            try:
                # SET LOCAL only survives inside an explicit transaction;
                # asyncpg autocommit would discard it before the fetch. With the
                # index-eligible probes above, hnsw.ef_search now actually
                # governs the ANN candidate-list size.
                async with conn.transaction():
                    await conn.execute(f"SET LOCAL hnsw.ef_search = {effective_ef}")
                    rows = await conn.fetch(sql_final, *bind_params)
                for row in rows:
                    similarity = float(row["similarity"]) if row["similarity"] is not None else 0.0
                    md = self._parse_row_metadata(row, extra={"source": "semantic", "semantic_score": similarity})
                    doc = Document(id=row["id"], content=row["content"], metadata=md)
                    results.append((doc, similarity))
            except Exception as e:
                logger.error(f"PGVector semantic search failed: {e}", exc_info=True)
                raise

        return results

    async def fetch_embeddings_by_ids(self, ids: list[str]) -> dict[str, list[float]]:
        """Fetch stored vector embeddings for final result ids."""
        if not ids:
            return {}
        await self._ensure_pool()
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, embedding FROM {self.table_name} WHERE id = ANY($1::text[])",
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
        self, query: str, top_k: int, metadata_filters: dict | None = None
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

        params: list[Any] = [query.strip()]
        where_parts: list[str] = ["content_tsvector @@ websearch_to_tsquery('english', $1)"]

        if self.kb_id:
            params.append(self.kb_id)
            where_parts.append(f"kb_id = ${len(params)}")

        meta_where, meta_params = self._compile_filters(metadata_filters, start_param=len(params) + 1)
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
            FROM {self.table_name}
            WHERE {where_clause}
            ORDER BY rank DESC, id ASC
            LIMIT ${len(params) + 1}
        """
        params.append(top_k)

        results: list[tuple[Document, float]] = []

        await self._ensure_pool()
        async with self._pool.acquire() as conn:
            try:
                rows = await conn.fetch(sql, *params)

                for row in rows:
                    rank = float(row["rank"]) if row["rank"] is not None else 0.0
                    md = self._parse_row_metadata(
                        row,
                        extra={
                            "source": "keyword",
                            "search_source": "keyword",
                            "ts_rank_score": rank,
                            "fts_rank": rank,
                        },
                    )
                    doc = Document(id=row["id"], content=row["content"], metadata=md)
                    results.append((doc, rank))

            except Exception as e:
                logger.error(f"PostgreSQL FTS keyword search failed: {e}", exc_info=True)
                raise

        return results

    async def document_count(self) -> int:
        """Return number of documents for current kb_id."""
        await self._ensure_pool()
        async with self._pool.acquire() as conn:
            try:
                if self.kb_id:
                    row = await conn.fetchrow(
                        f"SELECT COUNT(*) AS c FROM {self.table_name} WHERE kb_id = $1",
                        self.kb_id,
                    )
                else:
                    row = await conn.fetchrow(f"SELECT COUNT(*) AS c FROM {self.table_name}")
                return int(row["c"]) if row and row["c"] is not None else 0
            except Exception as e:  # noqa: BLE001 — diagnostic; return 0 on DB failure
                logger.warning(f"PG document_count failed: {e}")
                return 0

    async def distinct_source_files(self) -> set[str]:
        """Return distinct ``source_file`` identities indexed for this KB."""
        if not self.kb_id:
            return set()
        await self._ensure_pool()
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT DISTINCT source_file FROM {self.table_name} WHERE kb_id = $1",
                self.kb_id,
            )
        return {row["source_file"] for row in rows if row["source_file"]}

    async def cache_fingerprints(self) -> set[str]:
        """Return distinct KB cache fingerprints stored on indexed chunks."""
        if not self.kb_id:
            return set()
        await self._ensure_pool()
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT DISTINCT chunk_metadata->>'kb_cache_fingerprint' AS fingerprint
                FROM {self.table_name}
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
        if not self.kb_id:
            return 0
        await self._ensure_pool()
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                f"""
                UPDATE {self.table_name}
                SET chunk_metadata = COALESCE(chunk_metadata, '{{}}'::jsonb)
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
        """Look up one document by id.

        Returns `None` for a clean miss; raises `RuntimeError` on backend
        failure. The chunk-details endpoint
        (`app/endpoints/knowledge_bases/chunk_details.py`) is the only
        production caller and explicitly handles both branches — the miss
        becomes a 404 and the raise becomes a 500. If a future caller
        wants to swallow backend failures (e.g. `for chunk in batch:`
        loops where one bad row shouldn't kill the whole pass), it should
        catch `RuntimeError` at its own boundary rather than reverting
        this function to silent-return-None semantics, which would hide
        connectivity issues from the existing 500 path.
        """
        # An unscoped ``WHERE id = $1`` would let a same-tenant caller read
        # chunks from any KB sharing the table. KB-backed instances always
        # carry a kb_id (``KnowledgeBase._create_vector_db``); an unscoped
        # instance calling this is a caller bug, not a lookup miss.
        if not self.kb_id:
            raise RuntimeError("fetch_document_by_id requires a KB-scoped PGVectorDB; kb_id is not set")
        await self._ensure_pool()
        async with self._pool.acquire() as conn:
            try:
                row = await conn.fetchrow(
                    f"SELECT id, content, chunk_metadata, source_file, "
                    f"document_id, chunk_index, s3_key "
                    f"FROM {self.table_name} WHERE id = $1 AND kb_id = $2",
                    doc_id,
                    self.kb_id,
                )
                if not row:
                    return None
                md = self._parse_row_metadata(row)
                return Document(id=row["id"], content=row["content"], metadata=md)
            except Exception as e:  # noqa: BLE001 — preserve lookup miss vs backend failure for callers
                logger.warning(f"PG fetch_document_by_id failed for doc_id={doc_id}: {e}")
                raise RuntimeError(f"Error fetching document by ID '{doc_id}'") from e

    async def _check_query_dim(self, query_embedding: list[float]) -> None:
        """Raise a typed error if ``query_embedding`` doesn't match the KB's dim.

        Semantic/hybrid searches need the query vector to match the stored
        vector dim. pgvector will eventually reject a mismatch with a
        low-level message, but by then the SQL has built and the error
        surfaces deep in the stack. Catching it here gives the caller an
        actionable message naming the KB and the expected dim.

        Falls back silently when the KB has no rows yet (nothing to check
        against) and when the embedding column is empty, matching the
        freshly-created-KB path.
        """
        if not query_embedding:
            return
        # Admin-scoped PGVectorDB instances (e.g. diagnostics scripts) are
        # constructed without a ``kb_id``. The validation SELECT would silently
        # match every row in every KB if we let ``WHERE kb_id = NULL``
        # evaluate, and NULL = NULL is false in SQL anyway — result: no rows,
        # no cache populated, validation silently skipped on every call. Bail
        # early and skip the check explicitly instead.
        if not self.kb_id:
            return
        query_dim = len(query_embedding)

        if self._cached_kb_dim is None and not self._dim_check_disabled:
            await self._ensure_pool()
            try:
                async with self._pool.acquire() as conn:
                    row = await conn.fetchrow(
                        f"SELECT embedding_dim FROM {self.table_name} "
                        f"WHERE kb_id = $1 AND embedding_dim IS NOT NULL LIMIT 1",
                        self.kb_id,
                    )
            except asyncpg.exceptions.UndefinedColumnError:
                # Pre-migration DB: migration 0026 hasn't been applied yet and
                # ``_bootstrap()`` — which carries the catch-up ``ALTER TABLE
                # ADD COLUMN IF NOT EXISTS`` — hasn't run on this KB instance
                # either. That only happens for DB-backed KBs with no
                # ``source_paths`` (``knowledge_base.py`` init path that
                # skips ``build_or_load``). Skip validation rather than
                # regress search on existing KBs. Sticky-flag the skip so
                # every subsequent search on this instance doesn't re-run
                # the same failing SELECT — the next ingest runs
                # ``_bootstrap()`` which recreates the column, at which
                # point ``add_document_chunks`` refreshes ``_cached_kb_dim``
                # directly and re-enables the check.
                self._dim_check_disabled = True
                logger.warning(
                    "embedding_dim column missing on kb_documents — dim validation skipped",
                    extra={"kb_id": self.kb_id},
                )
                return
            # ``is not None`` rather than truthy: an embedder that returns a
            # zero-length vector is an upstream bug, but if it ever happens
            # we still want the validator to surface the mismatch instead of
            # silently skipping because ``row["embedding_dim"]`` was 0.
            if row is not None and row["embedding_dim"] is not None:
                self._cached_kb_dim = int(row["embedding_dim"])

        if self._dim_check_disabled:
            return

        expected = self._cached_kb_dim
        if expected is not None and expected != query_dim:
            raise VectorDBError(
                message=(
                    f"Embedding dimension mismatch: KB {self.kb_id!r} stores "
                    f"{expected}-dim vectors but the query is {query_dim}-dim. "
                    "Re-initialize the KB with a matching embedder, or use a "
                    "query embedder whose dimension matches the existing index."
                ),
                db_type="pgvector",
                operation="search",
                details={"kb_id": self.kb_id, "expected_dim": expected, "got_dim": query_dim},
                retryable=False,
            )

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
    ) -> list[tuple[Document, float]]:
        logger.debug(f"PGVector.search called with search_type='{search_type}', top_k={top_k}")
        if search_type != "keyword":
            await self._check_query_dim(query_embedding)
        return await self.hybrid_search(
            query_embedding=query_embedding,
            query=query,
            top_k=top_k,
            threshold=threshold,
            search_type=search_type,
            metadata_filters=metadata_filters,
            alpha=alpha,
            rrf_k=rrf_k,
            freshness_boost=freshness_boost,
            freshness_half_life_days=freshness_half_life_days,
            title_alpha=title_alpha,
            field_alphas=field_alphas,
        )

    async def load(self, _path: str):
        """Initialize connection pool."""
        await self._bootstrap()

    # Range operators keyed by filter DSL token.
    _RANGE_OPS: dict[str, str] = {"$gte": ">=", "$lte": "<=", "$gt": ">", "$lt": "<"}
    # Membership/equality operators handled explicitly in add_simple_clause —
    # their SQL shape isn't a single comparator the way the range ops are.
    _MEMBERSHIP_OPS: frozenset[str] = frozenset({"$eq", "$ne", "$in", "$nin", "$exists"})
    _LOGICAL_OPS = ("$and", "$or", "$not")
    # Metadata fields are spliced into SQL string-literal positions via
    # f-string (``chunk_metadata->> 'field'``) because asyncpg can't
    # parameterize JSON path keys. Restrict to a plain identifier shape so
    # a caller-supplied key can't break out of the literal and inject SQL.
    _VALID_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

    def _compile_filters(self, filters: dict[str, Any] | None, *, start_param: int = 1) -> tuple[str, list[Any]]:
        """Compile a metadata-filter dict into a SQL ``WHERE`` fragment and bind params.

        ``start_param`` is the first placeholder index to emit. Callers that
        already have bound params should pass ``len(existing_params) + 1`` so
        the emitted placeholders line up at dispatch time.

        Raises ``ValueError`` when a field key isn't a simple identifier.
        Field keys are spliced directly into the SQL text (JSON path keys
        can't be parameterized), so anything beyond plain identifiers is
        rejected rather than sanitized.
        """
        if not filters:
            return "", []

        params: list[Any] = []

        def add_simple_clause(field: str, value: Any) -> str:
            if not self._VALID_FIELD_RE.match(field):
                raise ValueError(f"Invalid metadata filter field {field!r}: must match [A-Za-z_][A-Za-z0-9_]*")
            is_date_field = field in ("created_date", "modified_date", "date")
            cast = "date" if is_date_field else "text"
            left = f"(chunk_metadata->> '{field}')" + ("::date" if is_date_field else "")

            def _to_param(v: Any) -> Any:
                if is_date_field and isinstance(v, str):
                    try:
                        return datetime.date.fromisoformat(v)
                    except ValueError:
                        return v
                return v

            if isinstance(value, dict) and any(op.startswith("$") for op in value):
                supported = set(self._RANGE_OPS) | self._MEMBERSHIP_OPS
                unknown_ops = set(value) - supported
                if unknown_ops:
                    raise ValueError(
                        f"Unsupported metadata filter operators for field {field!r}: {sorted(unknown_ops)}"
                    )

                def _bind_param(v: Any) -> int:
                    params.append(_to_param(v))
                    return len(params) + start_param - 1

                def _compile_op(op: str, v: Any) -> str:
                    if op in self._RANGE_OPS:
                        return f"{left} {self._RANGE_OPS[op]} ${_bind_param(v)}::{cast}"
                    if op == "$eq":
                        return f"{left} = ${_bind_param(v)}::{cast}"
                    if op == "$ne":
                        # Match in-memory semantics: missing field rejects.
                        # Without ``IS NOT NULL`` Postgres NULL-propagation
                        # would also reject missing fields, but be explicit.
                        return f"({left} IS NOT NULL AND {left} != ${_bind_param(v)}::{cast})"
                    if op in ("$in", "$nin"):
                        if not isinstance(v, list):
                            raise ValueError(f"{op} expects a list, got {type(v).__name__}")
                        if not v:
                            return "FALSE" if op == "$in" else "TRUE"
                        placeholders = ", ".join(f"${_bind_param(item)}::{cast}" for item in v)
                        if op == "$in":
                            return f"{left} IN ({placeholders})"
                        # $nin: missing field rejects (matches in-memory).
                        return f"({left} IS NOT NULL AND {left} NOT IN ({placeholders}))"
                    # $exists: presence is on the JSON key, not the value cast.
                    if not isinstance(v, bool):
                        raise ValueError(f"$exists expects a bool, got {type(v).__name__}")
                    has_key = f"chunk_metadata ? '{field}'"
                    return has_key if v else f"NOT ({has_key})"

                parts = [_compile_op(op, v) for op, v in value.items()]
                return "(" + " AND ".join(parts) + ")"

            if isinstance(value, list):
                # ``IN ()`` is a Postgres syntax error. An empty allow-list
                # means "match nothing", so emit FALSE rather than crashing.
                if not value:
                    return "FALSE"
                placeholders = []
                for v in value:
                    params.append(_to_param(v))
                    placeholders.append(f"${len(params) + start_param - 1}::{cast}")
                # Use ``left`` so date fields get the ``::date`` cast on the
                # column expression, matching the scalar/range branches.
                return f"{left} IN (" + ", ".join(placeholders) + ")"

            params.append(_to_param(value))
            idx = len(params) + start_param - 1
            return f"{left} = ${idx}::{cast}"

        def compile_node(node: Any) -> str:
            if not isinstance(node, dict):
                return "FALSE"
            # Top-level {} is handled as no filter above; nested {} is the
            # true identity needed by logical composition and $not.
            if not node:
                return "TRUE"

            local_clauses: list[str] = []
            if "$and" in node:
                parts = [compile_node(child) for child in node["$and"]]
                local_clauses.append("(" + " AND ".join(parts) + ")" if parts else "TRUE")
            if "$or" in node:
                parts = [compile_node(child) for child in node["$or"]]
                local_clauses.append("(" + " OR ".join(parts) + ")" if parts else "FALSE")
            if "$not" in node:
                inner = compile_node(node["$not"])
                local_clauses.append(f"NOT ({inner})")
            for field, value in node.items():
                if field in self._LOGICAL_OPS:
                    continue
                # ``date`` aliases both ``created_date`` and ``modified_date``.
                if field == "date":
                    clause_created = add_simple_clause("created_date", value)
                    clause_modified = add_simple_clause("modified_date", value)
                    local_clauses.append(f"(({clause_created}) OR ({clause_modified}))")
                else:
                    local_clauses.append(add_simple_clause(field, value))
            return " AND ".join(local_clauses)

        return compile_node(filters), params

    async def get_stats(self) -> dict[str, Any]:
        """
        Get database statistics.

        Returns:
            Dictionary with database statistics
        """
        try:
            await self._ensure_pool()
            async with self._pool.acquire() as conn:
                # Get document count for this KB
                doc_count = await conn.fetchval(
                    f"SELECT COUNT(*) FROM {self.table_name} WHERE kb_id = $1",
                    self.kb_id,
                )

                # Get table info
                table_info = await conn.fetchrow(
                    """
                    SELECT
                        schemaname,
                        tablename,
                        pg_size_pretty(pg_total_relation_size(schemaname||'.'||tablename)) as size
                    FROM pg_tables
                    WHERE tablename = $1
                    """,
                    self.table_name,
                )

                pgvector_stats = {
                    "total_documents": doc_count,
                    "kb_id": self.kb_id,
                    "table_name": self.table_name,
                    "embedding_dimension": self.embedding_dim,
                    "additional_vector_fields": self.additional_vector_fields,
                }

                if table_info:
                    pgvector_stats.update(
                        {
                            "table_size": table_info["size"],
                            "schema": table_info["schemaname"],
                        }
                    )

        except Exception as e:  # noqa: BLE001 — diagnostic stats collection
            logger.warning(f"Failed to get PGVector stats: {e}")
            pgvector_stats = {
                "total_documents": 0,
                "kb_id": self.kb_id,
                "table_name": self.table_name,
                "error": str(e),
            }

        return {"database_type": "PGVector", **pgvector_stats}

    async def close(self) -> None:
        """
        Clean up database connection pool and unregister from resource manager.
        """
        try:
            self._pool = None

            logger.debug(f"PGVector database connection closed for KB {self.kb_id}")

        except Exception as e:  # noqa: BLE001 — teardown; don't mask other cleanup errors
            logger.error(f"Error during PGVector database cleanup: {e}")
            # Don't re-raise to avoid masking other cleanup errors


async def fetch_neighbor_chunks_across_kbs(
    requests: list[tuple[PGVectorDB, str, int, int]],
) -> dict[tuple[str, str], list[Document]]:
    """Fetch the chunk windows ``(database, document_id, center, window)`` of any number of KBs.

    Issues one SELECT per distinct ``(dsn, table_name)`` -- one in practice, since
    every KB of a tenant shares the tenant ``kb_documents`` table -- so the round
    trips do not grow with the number of KBs or documents. Returns each
    ``(kb_id, document_id)`` window's chunks in ``chunk_index`` order.
    """
    groups: dict[tuple[str, str], list[tuple[PGVectorDB, str, int, int]]] = {}
    for request in requests:
        database = request[0]
        groups.setdefault((database._dsn, database.table_name), []).append(request)

    fetched: dict[tuple[str, str], list[Document]] = {}
    for (_dsn, table_name), group in groups.items():
        conditions: list[str] = []
        params: list[object] = []
        for database, document_id, center, window in group:
            base = len(params)
            conditions.append(
                f"(kb_id = ${base + 1} AND document_id = ${base + 2} "
                f"AND chunk_index BETWEEN ${base + 3} AND ${base + 4})"
            )
            params.extend([database.kb_id, document_id, max(center - window, 0), center + window])
        pool_owner = group[0][0]
        await pool_owner._ensure_pool()
        async with pool_owner._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, content, chunk_metadata, source_file, chunk_index, document_id, s3_key, kb_id "
                f"FROM {table_name} WHERE {' OR '.join(conditions)} "
                f"ORDER BY kb_id, document_id, chunk_index ASC",
                *params,
            )
        for row in rows:
            key = (str(row["kb_id"]), row["document_id"])
            fetched.setdefault(key, []).append(
                Document(id=row["id"], content=row["content"], metadata=PGVectorDB._parse_row_metadata(row))
            )
    return fetched
