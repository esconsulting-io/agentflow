"""
PGVector vector database implementation using shared hybrid search components.

This implementation integrates PostgreSQL with the pgvector extension as a
vector database backend, while reusing the HybridSearchMixin to provide
keyword search via PostgreSQL full-text search (FTS), result fusion, and
context-window features consistent with other backends.

Notes:
- We use asyncpg for async operations.
- On initialization, we ensure the vector extension and required tables/indexes
  exist. These operations are idempotent.
- Embeddings are stored as pgvector type with cosine distance.
- Keyword search uses PostgreSQL FTS (tsvector/tsquery) for persistent, scalable search.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import os
from typing import Any, Literal

import asyncpg

from framework.database.connection import _build_tenant_database_url, get_current_tenant
from framework.knowledge.base import BaseVectorDB, Document
from framework.knowledge.exceptions import IndexingError
from framework.knowledge.mixins import HybridSearchMixin
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class PGVectorDB(BaseVectorDB, HybridSearchMixin):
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
        # Use tenant-aware DSN building when tenant context exists
        # Falls back to DATABASE_URL for backwards compatibility
        if dsn:
            self._dsn = dsn
        else:
            tenant = get_current_tenant()
            if tenant:
                # Build tenant-scoped DSN; asyncpg requires postgresql:// (not postgresql+asyncpg://)
                tenant_dsn = _build_tenant_database_url(tenant)
                self._dsn = tenant_dsn.replace("postgresql+asyncpg://", "postgresql://")
            else:
                self._dsn = os.getenv("DATABASE_URL")

        if not self._dsn:
            raise ValueError(
                "DATABASE_URL is required but not configured. "
                "Please set DATABASE_URL environment variable to a valid PostgreSQL connection string."
            )

        self._pool: asyncpg.Pool | None = None
        self._pool_loop = None  # Track owning event loop for the pool
        self.table_name = table_name
        self.kb_id = kb_id
        self.embedding_dim = embedding_dim  # optional hint to create vector column
        self.additional_vector_fields = additional_vector_fields or []

        # Register with resource manager
        from framework.knowledge.internals.resource_utils import resource_manager

        resource_manager.register_resource("pgvector_db", self)

    async def _ensure_pool(self):
        current_loop = asyncio.get_running_loop()
        # Recreate pool if missing or bound to a different event loop (pytest may change loops per test)
        if self._pool is None or self._pool_loop is not current_loop:
            if self._pool is not None:
                with contextlib.suppress(Exception):
                    await self._pool.close()
            self._pool = await asyncpg.create_pool(dsn=self._dsn, min_size=1, max_size=5)
            self._pool_loop = current_loop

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
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW(),
                    file_modified_at TIMESTAMPTZ,
                    s3_etag TEXT,
                    content_tsvector TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', COALESCE(content, ''))) STORED
                );
                """
            )

            await conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_kb ON {self.table_name}(kb_id);")
            with contextlib.suppress(Exception):
                await conn.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_doc_idx ON {self.table_name}(kb_id, document_id, chunk_index);"
                )
            with contextlib.suppress(Exception):
                await conn.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_src_idx ON {self.table_name}(kb_id, source_file, chunk_index);"
                )
            await conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_meta ON {self.table_name} USING GIN (chunk_metadata);"
            )
            with contextlib.suppress(Exception):
                await conn.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_fts ON {self.table_name} USING GIN (content_tsvector);"
                )

            # Create vector index for ANN search
            await self._create_vector_index(conn)

            # Create additional vector columns for configured fields
            for field in set(self.additional_vector_fields):
                col = f"{field}_embedding"
                with contextlib.suppress(Exception):
                    await conn.execute(
                        f"ALTER TABLE {self.table_name} ADD COLUMN IF NOT EXISTS {col} VECTOR{vec_dim_clause};"
                    )
                with contextlib.suppress(Exception):
                    await conn.execute(
                        f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_{field}_ivf ON {self.table_name} USING ivfflat ({col} vector_cosine_ops) WITH (lists = 100);"
                    )

    async def _create_vector_index(self, conn) -> None:
        """
        Create optimal vector index for ANN search.

        Tries HNSW first (better performance), falls back to IVFFlat if unavailable.
        """
        index_name_hnsw = f"idx_{self.table_name}_emb_hnsw"
        index_name_ivf = f"idx_{self.table_name}_emb_ivf"

        # Check if HNSW index already exists
        index_exists = await conn.fetchval(f"""
            SELECT EXISTS (
                SELECT 1 FROM pg_indexes
                WHERE indexname = '{index_name_hnsw}'
            );
        """)

        # Try HNSW first (better recall and performance)
        try:
            if not index_exists:
                logger.info(f"Creating HNSW index for {self.table_name}...")

            await conn.execute(f"""
                CREATE INDEX IF NOT EXISTS {index_name_hnsw}
                ON {self.table_name}
                USING hnsw (embedding vector_cosine_ops)
                WITH (m = 24, ef_construction = 200);
            """)

            if not index_exists:
                logger.info("HNSW index created successfully")
            else:
                logger.debug(f"HNSW index already exists for {self.table_name}")
            return
        except Exception as e:
            logger.warning(f"HNSW index creation failed (may not be supported): {e}")

        # Fall back to IVFFlat
        try:
            # Calculate optimal lists parameter based on dataset size
            count_result = await conn.fetchval(f"SELECT COUNT(*) FROM {self.table_name} WHERE kb_id = $1", self.kb_id)
            total_records = count_result or 0

            # Dynamic lists calculation (from Agno)
            if total_records < 1000:
                num_lists = max(int(total_records / 100), 1)
            elif total_records < 1000000:
                num_lists = max(int(total_records / 1000), 1)
            else:
                from math import sqrt

                num_lists = max(int(sqrt(total_records)), 1)

            logger.info(f"Creating IVFFlat index with {num_lists} lists for {total_records} records...")
            await conn.execute(f"""
                CREATE INDEX IF NOT EXISTS {index_name_ivf}
                ON {self.table_name}
                USING ivfflat (embedding vector_cosine_ops)
                WITH (lists = {num_lists});
            """)
            logger.info("IVFFlat index created successfully")
        except Exception as e:
            logger.warning(f"Vector index creation failed: {e}")

    async def fetch_document_chunks(self, document_id: str) -> list[Document]:
        """
        Fetch all chunks for a given logical document (document_id), ordered by chunk_index.
        """
        await self._ensure_pool()
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT id, content, chunk_metadata, source_file, document_id, chunk_index
                FROM {self.table_name}
                WHERE kb_id = $1 AND document_id = $2
                ORDER BY chunk_index ASC
                """,
                self.kb_id,
                document_id,
            )
        documents: list[Document] = []
        for r in rows:
            md_raw = r["chunk_metadata"]
            if isinstance(md_raw, str):
                try:
                    md = json.loads(md_raw)
                except Exception:
                    md = {}
            else:
                md = md_raw or {}
            try:
                if "source_file" not in md and "source_file" in r:
                    md["source_file"] = r["source_file"]
                if "document_id" not in md and "document_id" in r:
                    md["document_id"] = r["document_id"]
                if "chunk_index" not in md and "chunk_index" in r:
                    md["chunk_index"] = r["chunk_index"]
            except Exception:
                pass
            documents.append(Document(id=r["id"], content=r["content"], metadata=md))
        return documents

    async def fetch_neighbor_chunks(self, doc_id: str, center_index: int, window: int) -> list[Document]:
        """
        Fetch a small window of neighboring chunks around a given chunk_index for a document.
        """
        await self._ensure_pool()
        start = max(center_index - window, 0)
        end = center_index + window
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT id, content, chunk_metadata, chunk_index
                FROM {self.table_name}
                WHERE kb_id = $1 AND document_id = $2 AND chunk_index BETWEEN $3 AND $4
                ORDER BY chunk_index ASC
                """,
                self.kb_id,
                doc_id,
                start,
                end,
            )
        documents: list[Document] = []
        for r in rows:
            md_raw = r["chunk_metadata"]
            if isinstance(md_raw, str):
                try:
                    md = json.loads(md_raw)
                except Exception:
                    md = {}
            else:
                md = md_raw or {}
            # Ensure chunk_index present in metadata for downstream logic
            try:
                if isinstance(md, dict) and "chunk_index" not in md and "chunk_number" not in md:
                    md["chunk_index"] = r["chunk_index"]
            except Exception:
                pass
            documents.append(Document(id=r["id"], content=r["content"], metadata=md))
        return documents

    async def fetch_neighbor_chunks_batch(
        self,
        requests: list[tuple[str, int, int]],
    ) -> dict[str, list[Document]]:
        """Fetch neighbor chunks for multiple (document_id, center, window) in one round-trip."""
        if not requests:
            return {}
        await self._ensure_pool()

        # Build a single query with OR-ed range conditions per document
        conditions: list[str] = []
        params: list[object] = [self.kb_id]  # $1
        idx = 2
        for doc_id, center, window in requests:
            start = max(center - window, 0)
            end = center + window
            conditions.append(f"(document_id = ${idx} AND chunk_index BETWEEN ${idx + 1} AND ${idx + 2})")
            params.extend([doc_id, start, end])
            idx += 3

        sql = (
            f"SELECT id, content, chunk_metadata, chunk_index, document_id "
            f"FROM {self.table_name} "
            f"WHERE kb_id = $1 AND ({' OR '.join(conditions)}) "
            f"ORDER BY document_id, chunk_index ASC"
        )

        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)

        result: dict[str, list[Document]] = {}
        for r in rows:
            md_raw = r["chunk_metadata"]
            if isinstance(md_raw, str):
                try:
                    md = json.loads(md_raw)
                except Exception:
                    md = {}
            else:
                md = md_raw or {}
            if isinstance(md, dict) and "chunk_index" not in md and "chunk_number" not in md:
                md["chunk_index"] = r["chunk_index"]
            doc_id = r["document_id"]
            result.setdefault(doc_id, []).append(Document(id=r["id"], content=r["content"], metadata=md))
        return result

    async def fetch_neighbors_by_chunk_id(self, chunk_id: str, window: int) -> list[Document]:
        """
        Deterministic neighbor fetch using the chunk id pattern '<prefix>_<index>'.
        Computes neighbor ids and fetches them in a single query.
        """
        await self._ensure_pool()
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
            except Exception:
                ids = []
        elif "_" in chunk_id:
            # Legacy underscore format: <prefix>_<index>
            try:
                prefix, idx_str = chunk_id.rsplit("_", 1)
                center_index = int(idx_str)
                ids = [f"{prefix}_{i}" for i in range(max(center_index - window, 0), center_index + window + 1)]
            except Exception:
                ids = []
        else:
            ids = []
        if not ids:
            return []
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT id, content, chunk_metadata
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
            md_raw = r["chunk_metadata"]
            if isinstance(md_raw, str):
                try:
                    md = json.loads(md_raw)
                except Exception:
                    md = {}
            else:
                md = md_raw or {}
            # Ensure chunk_index present based on suffix
            try:
                if ":" in r["id"]:
                    md["chunk_index"] = int(r["id"].rsplit(":", 1)[1])
                else:
                    md["chunk_index"] = int(r["id"].rsplit("_", 1)[1])
            except Exception:
                pass
            docs.append(Document(id=r["id"], content=r["content"], metadata=md))
        return docs

    async def add_documents(
        self,
        documents: list[Document],
        embeddings: list[list[float]],
        title_embeddings: list[list[float]] | None = None,
        additional_field_embeddings: dict[str, list[list[float]]] | None = None,
    ):
        if not documents:
            return
        if len(documents) != len(embeddings):
            raise IndexingError(
                message="Document and embedding count mismatch",
                document_count=len(documents),
                details={},
            )

        await self._bootstrap()

        # Build canonical ID mapping for all documents
        canonical_ids = []
        records = []
        for _i, (doc, emb) in enumerate(zip(documents, embeddings, strict=False)):
            md = doc.metadata or {}
            # Normalize metadata to a JSON-serializable dict
            # Prefer flattened mapping so custom fields are top-level (for filters_sql)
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
            emb_vec = "[" + ", ".join(str(float(x)) for x in emb) + "]"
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
            records.append((canonical_id, self.kb_id, doc.content, json.dumps(md, default=_json_default), emb_vec))

        async with self._pool.acquire() as conn:
            # Prepare statement with parameterized embedding
            # Upsert by id
            await conn.executemany(
                f"""
                INSERT INTO {self.table_name} (id, kb_id, content, chunk_metadata, embedding)
                VALUES ($1, $2, $3, $4::jsonb, $5::vector)
                ON CONFLICT (id) DO UPDATE SET
                    kb_id = EXCLUDED.kb_id,
                    content = EXCLUDED.content,
                    chunk_metadata = EXCLUDED.chunk_metadata,
                    embedding = EXCLUDED.embedding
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
                        updates.append((canonical_ids[i], emb))
                    try:
                        # Ensure we cast to vector explicitly
                        updates_vec = [
                            (doc_id, "[" + ", ".join(str(float(x)) for x in vec) + "]") for doc_id, vec in updates
                        ]
                        await conn.executemany(
                            f"UPDATE {self.table_name} SET {col} = $2::vector WHERE id = $1;",
                            updates_vec,
                        )
                    except Exception:
                        logger.warning("Failed to update title embeddings for %s", col, exc_info=True)

            # Update generic additional field embeddings
            if additional_field_embeddings:
                for field, embs in additional_field_embeddings.items():
                    if field not in self.additional_vector_fields:
                        continue
                    col = f"{field}_embedding"
                    updates = []
                    for i, emb in enumerate(embs):
                        updates.append((canonical_ids[i], emb))
                    try:
                        updates_vec = [
                            (doc_id, "[" + ", ".join(str(float(x)) for x in vec) + "]") for doc_id, vec in updates
                        ]
                        await conn.executemany(
                            f"UPDATE {self.table_name} SET {col} = $2::vector WHERE id = $1;",
                            updates_vec,
                        )
                    except Exception:
                        logger.warning("Failed to update field embeddings for %s", col, exc_info=True)

    # Incremental update methods for document-level operations
    async def add_document_chunks(
        self,
        document_id: str,
        chunks: list[Document],
        embeddings: list[list[float]],
        file_hash: str,
        s3_key: str | None = None,
        source_file: str | None = None,
        title_embeddings: list[list[float]] | None = None,
        additional_field_embeddings: dict[str, list[list[float]]] | None = None,
    ) -> None:
        """
        Add chunks for a specific document with file tracking.

        Args:
            document_id: Unique identifier for the source document
            chunks: List of Document objects (chunks)
            embeddings: Embeddings for each chunk
            file_hash: SHA256 hash of source file
            s3_key: S3 key where file is stored
            source_file: Original filename
            title_embeddings: Optional title/section title embeddings aligned with chunks
            additional_field_embeddings: Optional per-field embeddings aligned with chunks
        """
        if not chunks or not embeddings:
            return

        if len(chunks) != len(embeddings):
            raise ValueError(f"Chunks ({len(chunks)}) and embeddings ({len(embeddings)}) count mismatch")

        await self._bootstrap()

        # Compute canonical document_uuid for all chunks
        import uuid as _uuid

        canonical_filename = os.path.basename(source_file) if source_file else document_id
        canonical_key = f"{self.kb_id}/{canonical_filename}"
        document_uuid = _uuid.uuid5(_uuid.NAMESPACE_URL, canonical_key).hex
        kb_id = self.kb_id  # Store for use in update loops

        # Validate required parameters
        if not document_id:
            raise ValueError("document_id is required")
        if not source_file:
            raise ValueError("source_file is required")

        normalized_document_id = document_id
        normalized_source_file = source_file

        records = []
        for i, (chunk, emb) in enumerate(zip(chunks, embeddings, strict=False)):
            # Ensure chunk has document_id and chunk_index in metadata
            md = chunk.metadata or {}
            if hasattr(md, "model_dump"):
                md = md.model_dump()
            elif not isinstance(md, dict):
                md = dict(md)

            # Add tracking metadata
            md["document_id"] = normalized_document_id or document_id
            md["chunk_index"] = i

            # Extract source_file from metadata (chunking process sets this correctly)
            chunk_source_file = md.get("source_file") or normalized_source_file or normalized_document_id or document_id

            emb_vec = "[" + ", ".join(str(float(x)) for x in emb) + "]"
            # Canonical chunk ID: {kb_id}:{document_uuid}:{chunk_index}
            canonical_id = f"{self.kb_id}:{document_uuid}:{i}"

            records.append(
                (
                    canonical_id,
                    self.kb_id,
                    normalized_document_id or document_id,
                    i,  # chunk_index
                    chunk.content,
                    json.dumps(md),
                    chunk_source_file,  # Use source_file from metadata, not parameter
                    s3_key,
                    file_hash,
                    emb_vec,
                )
            )

        # Deduplicate records by ID
        seen_ids = set()
        unique_records = []
        for record in records:
            canonical_id = record[0]  # First element is the ID
            if canonical_id not in seen_ids:
                unique_records.append(record)
                seen_ids.add(canonical_id)

        if len(records) != len(unique_records):
            logger.info(f"Deduplicated {len(records) - len(unique_records)} duplicate chunks")

        async with self._pool.acquire() as conn:
            await conn.executemany(
                f"""
                INSERT INTO {self.table_name}
                (id, kb_id, document_id, chunk_index, content, chunk_metadata, source_file, s3_key, file_hash, embedding)
                VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9, $10::vector)
                ON CONFLICT (id) DO UPDATE SET
                    content = EXCLUDED.content,
                    chunk_metadata = EXCLUDED.chunk_metadata,
                    embedding = EXCLUDED.embedding,
                    file_hash = EXCLUDED.file_hash,
                    s3_key = EXCLUDED.s3_key,
                    updated_at = CURRENT_TIMESTAMP
                """,
                unique_records,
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
                    for i, (_chunk, emb) in enumerate(zip(chunks, title_embeddings, strict=False)):
                        canonical_id = f"{kb_id}:{document_uuid}:{i}"
                        updates.append((canonical_id, "[" + ", ".join(str(float(x)) for x in (emb or [])) + "]"))
                    with contextlib.suppress(Exception):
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
                    for i, (_chunk, emb) in enumerate(zip(chunks, embs, strict=False)):
                        canonical_id = f"{kb_id}:{document_uuid}:{i}"
                        updates.append((canonical_id, "[" + ", ".join(str(float(x)) for x in (emb or [])) + "]"))
                    with contextlib.suppress(Exception):
                        await conn.executemany(
                            f"UPDATE {self.table_name} SET {col} = $2::vector WHERE id = $1;",
                            updates,
                        )

        logger.info(f"Added {len(chunks)} chunks for document '{document_id}' to KB '{self.kb_id}'")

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

            # Extract row count from result
            deleted_count = int(result.split()[-1]) if result and result.startswith("DELETE") else 0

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

            # Extract updated count from result string
            updated_count = int(result.split()[-1]) if result and result.startswith("UPDATE") else 0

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

            deleted_count = int(result.split()[-1]) if result and result.startswith("DELETE") else 0

        logger.info(f"Deleted {deleted_count} chunks matching metadata filter")

        return deleted_count

    async def _semantic_search(
        self,
        query_embedding: list[float],
        top_k: int,
        threshold: float,
        metadata_filters: dict | None = None,
        filters_sql: str | None = None,
        title_alpha: float | None = None,
        field_alphas: dict[str, float] | None = None,
        query_title_embedding: list[float] | None = None,
        query_field_embeddings: dict[str, list[float]] | None = None,
        _ef_search: int = 200,  # HNSW query-time tuning parameter
    ) -> list[tuple[Document, float]]:
        await self._bootstrap()

        # Only push down kb_id and raw filters_sql. Apply metadata_filters in Python for correctness.
        params: list[Any] = []
        where_parts: list[str] = []
        if self.kb_id:
            kb_pos = len(params) + 1
            where_parts.append(f"kb_id = ${kb_pos}")
            params.append(self.kb_id)
        if filters_sql:
            fs = filters_sql.strip()
            fs_l = fs.lower()
            if any(
                tok in fs_l
                for tok in [
                    ";",
                    " drop ",
                    " delete ",
                    " update ",
                    " insert ",
                    "--",
                    "/*",
                    "*/",
                ]
            ):
                logger.warning("filters_sql rejected due to potentially unsafe content")
            else:
                where_parts.append(f"({fs})")
        where_clause = " AND ".join(where_parts)

        # Build fully in-SQL blended similarity with optional additional vector fields
        # weights: body_w + title_alpha + sum(field_alphas) = 1 (normalize if needed)
        local_title_alpha = float(title_alpha) if title_alpha is not None else 0.0
        local_field_alphas = dict(field_alphas) if field_alphas else {}
        total_extra = local_title_alpha + sum(v for v in local_field_alphas.values())
        body_weight = max(0.0, 1.0 - total_extra)

        # Compose SELECT with dynamic similarity blend
        # Normalize cosine distance [0,2] to similarity [0,1]
        select_parts = ["(1 - (embedding <=> $${emb_body}$$::vector)) * $${w_body}$$"]
        bind_vectors: list[tuple[str, list[float]]] = [("emb_body", query_embedding)]
        bind_weights: list[tuple[str, float]] = [("w_body", body_weight)]

        if local_title_alpha > 0.0 and (
            "title" in self.additional_vector_fields or "section_title" in self.additional_vector_fields
        ):
            title_col = "title_embedding" if "title" in self.additional_vector_fields else "section_title_embedding"
            select_parts.append(f"COALESCE((1 - ({title_col} <=> $${{emb_title}}$$::vector)), 0) * $${{w_title}}$$")
            bind_vectors.append(("emb_title", query_title_embedding or query_embedding))
            bind_weights.append(("w_title", local_title_alpha))

        for field, alpha in local_field_alphas.items():
            if field not in self.additional_vector_fields:
                continue
            col = (
                f"{field}_embedding"
                if field not in ("title", "section_title")
                else ("title_embedding" if field == "title" else "section_title_embedding")
            )
            key_vec = f"emb_{field}"
            key_w = f"w_{field}"
            select_parts.append(f"COALESCE((1 - ({col} <=> $${{{key_vec}}}$$::vector)), 0) * $${{{key_w}}}$$")
            qv = (query_field_embeddings or {}).get(field) or query_embedding
            bind_vectors.append((key_vec, qv))
            bind_weights.append((key_w, float(alpha)))

        blended_expr = " + ".join(select_parts)
        sql = f"SELECT id, content, chunk_metadata, document_id, chunk_index, source_file, ({blended_expr}) AS similarity FROM {self.table_name} "
        if where_clause:
            sql += f"WHERE {where_clause} "
        # Order by descending blended similarity with deterministic tie-breaker
        sql += "ORDER BY similarity DESC NULLS LAST, id ASC LIMIT $${limit}$$"

        # asyncpg does not natively support vector param; we pass as list and rely on pgvector codec
        results: list[tuple[Document, float]] = []
        async with self._pool.acquire() as conn:
            try:
                # Build dynamic query with proper bind positions in the order: existing params, vectors, weights, limit
                bind_params: list[Any] = list(params)

                # Track positions for replacements
                placeholder_positions: dict[str, int] = {}

                # Append vectors as pgvector literal strings to avoid codec issues
                for name, vec in bind_vectors:
                    vec_literal = "[" + ", ".join(str(float(x)) for x in vec) + "]"
                    bind_params.append(vec_literal)
                    placeholder_positions[name] = len(bind_params)

                # Append weights
                for name, w in bind_weights:
                    bind_params.append(w)
                    placeholder_positions[name] = len(bind_params)

                # Append limit
                bind_params.append(top_k)
                placeholder_positions["limit"] = len(bind_params)

                # Replace all placeholders with numbered params
                sql_final = sql
                for name, pos in placeholder_positions.items():
                    sql_final = sql_final.replace(f"$${{{name}}}$$", f"${pos}")

                # Use explicit transaction so SET LOCAL scopes correctly.
                # SET LOCAL only persists for the duration of the current transaction;
                # without this, asyncpg autocommit mode discards it before the fetch.
                async with conn.transaction():
                    await conn.execute(f"SET LOCAL hnsw.ef_search = {int(_ef_search)}")
                    rows = await conn.fetch(sql_final, *bind_params)
                unfiltered: list[tuple[Document, float]] = []
                for row in rows:
                    similarity = float(row["similarity"]) if row["similarity"] is not None else 0.0
                    # Ensure metadata is a dict (jsonb comes back as str if casted inadvertently)
                    md_raw = row.get("chunk_metadata") or row.get("metadata") or {}
                    if isinstance(md_raw, str):
                        try:
                            md = json.loads(md_raw)
                        except Exception:
                            md = {}
                    else:
                        md = md_raw or {}
                    # Flatten custom metadata for consistent filtering
                    if isinstance(md, dict) and isinstance(md.get("custom"), dict):
                        md = {**md, **md["custom"]}
                    if metadata_filters and not self.matches_metadata_filters(md, metadata_filters):
                        continue
                    # Merge critical columns back into metadata for downstream context expansion
                    md_out = {
                        **md,
                        "source": "semantic",
                        "semantic_score": similarity,
                    }
                    # Overwrite from columns (authoritative)
                    try:
                        md_out["document_id"] = row.get("document_id", md_out.get("document_id"))
                        md_out["chunk_index"] = row.get("chunk_index", md_out.get("chunk_index"))
                        md_out["source_file"] = row.get("source_file", md_out.get("source_file"))
                    except Exception:
                        pass
                    doc = Document(
                        id=row["id"],
                        content=row["content"],
                        metadata=md_out,
                    )
                    unfiltered.append((doc, similarity))
                    if similarity >= threshold:
                        results.append((doc, similarity))
            except Exception as e:
                logger.error(f"PGVector semantic search failed: {e}", exc_info=True)
                return []

        # If threshold filtered out everything, fall back to returning top_k best matches
        if not results and unfiltered:
            results = unfiltered[: top_k if top_k and top_k > 0 else len(unfiltered)]
        return results

    async def _keyword_search(
        self, query: str, top_k: int, metadata_filters: dict | None = None
    ) -> list[tuple[Document, float]]:
        """
        Perform keyword search using PostgreSQL full-text search (FTS).

        This replaces the in-memory BM25 implementation with persistent, scalable
        PostgreSQL native full-text search using tsvector and tsquery.

        Args:
            query: Search query string
            top_k: Number of results to return
            metadata_filters: Optional metadata filters

        Returns:
            List of (document, score) tuples from keyword search
        """
        await self._bootstrap()

        if not query or not query.strip():
            return []

        # Use websearch_to_tsquery for robust parsing of natural language queries.
        # Handles special characters, quoted phrases, and operators safely
        # (PG 11+). No manual tsquery construction needed.
        params: list[Any] = [query.strip()]
        where_parts: list[str] = ["content_tsvector @@ websearch_to_tsquery('english', $1)"]

        # Add kb_id filter if present
        if self.kb_id:
            params.append(self.kb_id)
            where_parts.append(f"kb_id = ${len(params)}")

        where_clause = " AND ".join(where_parts)

        # Use ts_rank_cd (cover density) for better scoring of chunked documents.
        # Flag 32 enables length normalization so scores are comparable across chunks.
        sql = f"""
            SELECT id, content, chunk_metadata, document_id, chunk_index, source_file,
                   ts_rank_cd(content_tsvector, websearch_to_tsquery('english', $1), 32) as rank
            FROM {self.table_name}
            WHERE {where_clause}
            ORDER BY rank DESC, id ASC
            LIMIT ${len(params) + 1}
        """
        params.append(top_k)

        results: list[tuple[Document, float]] = []

        async with self._pool.acquire() as conn:
            try:
                rows = await conn.fetch(sql, *params)

                raw_results: list[tuple[Document, float]] = []
                for row in rows:
                    rank = float(row["rank"]) if row["rank"] is not None else 0.0

                    # Parse metadata
                    md_raw = row.get("chunk_metadata") or {}
                    if isinstance(md_raw, str):
                        try:
                            md = json.loads(md_raw)
                        except Exception:
                            md = {}
                    else:
                        md = md_raw or {}

                    # Flatten custom metadata for filtering
                    if isinstance(md, dict) and isinstance(md.get("custom"), dict):
                        md = {**md, **md["custom"]}

                    # Apply metadata filters (Python-side for consistency with semantic search)
                    if metadata_filters and not self.matches_metadata_filters(md, metadata_filters):
                        continue

                    # Enrich metadata with search source and raw scores
                    md_out = {
                        **md,
                        "source": "keyword",
                        "search_source": "keyword",
                        "ts_rank_score": rank,
                    }

                    # Merge critical columns back into metadata
                    try:
                        md_out["document_id"] = row.get("document_id", md_out.get("document_id"))
                        md_out["chunk_index"] = row.get("chunk_index", md_out.get("chunk_index"))
                        md_out["source_file"] = row.get("source_file", md_out.get("source_file"))
                    except Exception:
                        pass

                    doc = Document(
                        id=row["id"],
                        content=row["content"],
                        metadata=md_out,
                    )
                    raw_results.append((doc, rank))

                # Apply min-max normalization across the result set
                results = self._normalize_ts_rank_scores(raw_results)

                # Update normalized score in metadata
                for doc, norm_score in results:
                    if hasattr(doc.metadata, "__setitem__"):
                        doc.metadata["ts_rank_normalized_score"] = norm_score

            except Exception as e:
                logger.error(f"PostgreSQL FTS keyword search failed: {e}", exc_info=True)
                return []

        return results

    @staticmethod
    def _normalize_ts_rank_scores(results: list[tuple[Document, float]]) -> list[tuple[Document, float]]:
        """
        Normalize ts_rank_cd scores to a floor..1.0 range using shifted min-max.

        Pure min-max forces the lowest result to 0.0 regardless of its actual
        relevance, which causes downstream RRF fusion to drop or under-weight
        results that are still relevant.  A floor of 0.1 ensures every result
        that made it past the database query retains a non-zero score.

        Args:
            results: List of (document, raw_score) tuples

        Returns:
            List of (document, normalized_score) tuples with scores in floor..1.0
        """
        if not results:
            return results

        _FLOOR = 0.1

        scores = [s for _, s in results]
        min_score = min(scores)
        max_score = max(scores)
        score_range = max_score - min_score

        if score_range <= 0.0:
            return [(doc, 1.0 if max_score > 0 else 0.0) for doc, _ in results]

        return [(doc, _FLOOR + (1.0 - _FLOOR) * (s - min_score) / score_range) for doc, s in results]

    async def get_field_scores(
        self,
        field: str,
        query_embedding: list[float],
        top_k: int,
        metadata_filters: dict | None = None,
        filters_sql: str | None = None,
    ) -> dict[str, float]:
        """Return per-doc similarity scores for a specific field's embedding column if present."""
        await self._bootstrap()
        col = (
            f"{field}_embedding"
            if field not in ("title", "section_title")
            else ("title_embedding" if field == "title" else "section_title_embedding")
        )
        where_clause, params = self._compile_filters(metadata_filters)
        if filters_sql:
            fs = filters_sql.strip()
            fs_l = fs.lower()
            if any(
                tok in fs_l
                for tok in [
                    ";",
                    " drop ",
                    " delete ",
                    " update ",
                    " insert ",
                    "--",
                    "/*",
                    "*/",
                ]
            ):
                fs = ""
            if fs:
                where_clause = f"({where_clause}) AND ({fs})" if where_clause else fs
        if self.kb_id:
            kb_pos = len(params) + 1
            where_clause = f"(kb_id = ${kb_pos}) AND ({where_clause})" if where_clause else f"kb_id = ${kb_pos}"
            params = params + [self.kb_id]

        sql = f"SELECT id, 1 - ({col} <-> $${{emb}}$$::vector) AS similarity FROM {self.table_name} "
        if where_clause:
            sql += f"WHERE {where_clause} "
        sql += f"ORDER BY {col} <-> $${{emb}}$$ NULLS LAST LIMIT $${{limit}}$$"
        results: dict[str, float] = {}
        async with self._pool.acquire() as conn:
            try:
                bind_params: list[Any] = list(params)
                # Bind vector and limit
                # Pass vector as pgvector literal to avoid codec issues
                vec_literal = "[" + ", ".join(str(float(x)) for x in query_embedding) + "]"
                bind_params.append(vec_literal)
                emb_pos = len(bind_params)
                bind_params.append(top_k)
                limit_pos = len(bind_params)

                # Replace placeholders
                sql_final = sql.replace("$${emb}$$", f"${emb_pos}").replace("$${limit}$$", f"${limit_pos}")
                rows = await conn.fetch(sql_final, *bind_params)
                for row in rows:
                    sim = float(row["similarity"]) if row["similarity"] is not None else 0.0
                    if sim > 0.0:
                        results[row["id"]] = sim
            except Exception as e:
                logger.warning(f"PG get_field_scores failed for field={field}: {e}")
        return results

    async def document_count(self) -> int:
        """Return number of documents for current kb_id."""
        await self._bootstrap()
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
            except Exception as e:
                logger.warning(f"PG document_count failed: {e}")
                return 0

    async def fetch_document_by_id(self, doc_id: str) -> Document:
        await self._bootstrap()
        async with self._pool.acquire() as conn:
            try:
                if self.kb_id:
                    row = await conn.fetchrow(
                        f"SELECT id, content, chunk_metadata, source_file, document_id, chunk_index FROM {self.table_name} WHERE id = $1 AND kb_id = $2",
                        doc_id,
                        self.kb_id,
                    )
                else:
                    row = await conn.fetchrow(
                        f"SELECT id, content, chunk_metadata, source_file, document_id, chunk_index FROM {self.table_name} WHERE id = $1",
                        doc_id,
                    )
                if not row:
                    return None  # type: ignore
                md_raw = row["chunk_metadata"]
                if isinstance(md_raw, str):
                    try:
                        md = json.loads(md_raw)
                    except Exception:
                        md = {}
                else:
                    md = md_raw or {}
                if isinstance(md, dict) and isinstance(md.get("custom"), dict):
                    md = {**md, **md["custom"]}
                # Merge critical fields
                try:
                    if "source_file" not in md and "source_file" in row:
                        md["source_file"] = row["source_file"]
                    if "document_id" not in md and "document_id" in row:
                        md["document_id"] = row["document_id"]
                    if "chunk_index" not in md and "chunk_index" in row:
                        md["chunk_index"] = row["chunk_index"]
                except Exception:
                    pass
                return Document(id=row["id"], content=row["content"], metadata=md)
            except Exception:
                return None  # type: ignore

    async def search(
        self,
        query_embedding: list[float],
        top_k: int,
        threshold: float,
        query: str,
        search_type: Literal["semantic", "keyword", "hybrid"] = "hybrid",
        context_window: int = 0,
        metadata_filters: dict | None = None,
        **kwargs,
    ) -> list[tuple[Document, float]]:
        logger.debug(f"PGVector.search called with search_type='{search_type}', top_k={top_k}")
        return await self.hybrid_search(
            query_embedding=query_embedding,
            query=query,
            top_k=top_k,
            threshold=threshold,
            search_type=search_type,
            context_window=context_window,
            metadata_filters=metadata_filters,
            # Pass through filters_sql for semantic stage
            filters_sql=kwargs.get("filters_sql"),
            alpha=kwargs.get("alpha"),
            rrf_k=kwargs.get("rrf_k"),
            freshness_boost=kwargs.get("freshness_boost"),
            freshness_half_life_days=kwargs.get("freshness_half_life_days"),
            title_alpha=kwargs.get("title_alpha"),
            query_title_embedding=kwargs.get("query_title_embedding"),
            field_alphas=kwargs.get("field_alphas"),
            query_field_embeddings=kwargs.get("query_field_embeddings"),
        )

    async def load(self, _path: str):
        """Initialize connection pool."""
        await self._bootstrap()

    def _compile_filters(self, filters: dict[str, Any] | None) -> tuple[str, list[Any]]:
        if not filters:
            return "", []

        params: list[Any] = []

        def add_simple_clause(field: str, value: Any):
            is_date_field = field in ("created_date", "modified_date", "date")

            def _to_param(v: Any) -> Any:
                if is_date_field and isinstance(v, str):
                    try:
                        return datetime.date.fromisoformat(v)
                    except Exception:
                        return v
                return v

            if isinstance(value, dict) and any(op.startswith("$") for op in value):
                parts = []
                for op, v in value.items():
                    idx_inner = len(params) + 1
                    if op == "$gte":
                        if is_date_field:
                            parts.append(f"(metadata->> '$${{f}}$$')::date >= ${idx_inner}::date")
                        else:
                            parts.append(f"(metadata->> '$${{f}}$$') >= ${idx_inner}::text")
                    elif op == "$lte":
                        if is_date_field:
                            parts.append(f"(metadata->> '$${{f}}$$')::date <= ${idx_inner}::date")
                        else:
                            parts.append(f"(metadata->> '$${{f}}$$') <= ${idx_inner}::text")
                    elif op == "$gt":
                        if is_date_field:
                            parts.append(f"(metadata->> '$${{f}}$$')::date > ${idx_inner}::date")
                        else:
                            parts.append(f"(metadata->> '$${{f}}$$') > ${idx_inner}::text")
                    elif op == "$lt":
                        if is_date_field:
                            parts.append(f"(metadata->> '$${{f}}$$')::date < ${idx_inner}::date")
                        else:
                            parts.append(f"(metadata->> '$${{f}}$$') < ${idx_inner}::text")
                    else:
                        parts.append(f"(metadata->> '$${{f}}$$') = ${idx_inner}::text")
                    params.append(_to_param(v))
                clause = " AND ".join(parts).replace("$${f}$$", field)
                return f"({clause})"
            elif isinstance(value, list):
                # IN list
                placeholders = []
                for v in value:
                    params.append(_to_param(v))
                    placeholders.append(f"${len(params)}")
                return "(metadata->> '$${f}$$') IN (" + ", ".join(placeholders) + ")".replace("$${f}$$", field)
            else:
                params.append(_to_param(value))
                return f"(metadata->> '$${{f}}$$') = ${len(params)}::text".replace("$${f}$$", field)

        def compile_node(node: Any) -> str:
            if not isinstance(node, dict):
                return ""
            if "$and" in node:
                parts = [compile_node(n) for n in node["$and"]]
                parts = [p for p in parts if p]
                return "(" + " AND ".join(parts) + ")" if parts else ""
            if "$or" in node:
                parts = [compile_node(n) for n in node["$or"]]
                parts = [p for p in parts if p]
                return "(" + " OR ".join(parts) + ")" if parts else ""
            if "$not" in node:
                inner = compile_node(node["$not"]) or ""
                return f"NOT ({inner})" if inner else ""
            local_clauses: list[str] = []
            for field, value in node.items():
                if field in ("$and", "$or", "$not"):
                    continue
                # Alias mapping for date
                if field == "date":
                    clause_created = add_simple_clause("created_date", value)
                    clause_modified = add_simple_clause("modified_date", value)
                    local_clauses.append(f"(({clause_created}) OR ({clause_modified}))")
                else:
                    local_clauses.append(add_simple_clause(field, value))
            return " AND ".join(local_clauses)

        where_sql = compile_node(filters)
        return where_sql, params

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

        except Exception as e:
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
            if self._pool:
                await self._pool.close()
                self._pool = None

            # Unregister from resource manager
            from framework.knowledge.internals.resource_utils import resource_manager

            resource_manager.unregister_resource("pgvector_db", self)

            logger.debug(f"PGVector database connection closed for KB {self.kb_id}")

        except Exception as e:
            logger.error(f"Error during PGVector database cleanup: {e}")
            # Don't re-raise to avoid masking other cleanup errors
