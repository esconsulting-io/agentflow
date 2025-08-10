"""
PGVector vector database implementation using shared hybrid search components.

This implementation integrates PostgreSQL with the pgvector extension as a
vector database backend, while reusing the HybridSearchMixin to provide BM25
keyword search, result fusion, and context-window features consistent with
other backends.

Notes:
- We use asyncpg for async operations.
- On initialization, we ensure the vector extension and required tables/indexes
  exist. These operations are idempotent.
- Embeddings are stored as pgvector type with cosine distance.
"""

from __future__ import annotations

import os
from typing import List, Tuple, Any, Dict, Optional, Literal

import asyncio
import json
import asyncpg

from framework.knowledge.base import BaseVectorDB, Document
from framework.knowledge.mixins import HybridSearchMixin
from framework.knowledge.exceptions import VectorDBError, IndexingError, SearchError, log_and_handle_error
from framework.logging.enhanced_logger import get_logger
from framework.knowledge.search_config import distance_to_similarity

logger = get_logger()


class PGVectorVectorDB(BaseVectorDB, HybridSearchMixin):
    """
    PostgreSQL + pgvector implementation with shared hybrid search behavior.
    """

    def __init__(
        self,
        dsn: Optional[str] = None,
        table_name: str = "kb_documents",
        kb_id: Optional[str] = None,
        content_type: str = "general",
        fusion_strategy: str = "rrf",
        embedding_dim: Optional[int] = None,
    ):
        super().__init__(content_type=content_type, fusion_strategy=fusion_strategy)
        self._dsn = dsn or os.getenv("PG_DSN")
        if not self._dsn:
            # Also support separate env vars
            host = os.getenv("PG_HOST", "localhost")
            port = os.getenv("PG_PORT", "5432")
            user = os.getenv("PG_USER", "postgres")
            password = os.getenv("PG_PASSWORD", "")
            database = os.getenv("PG_DATABASE", "postgres")
            self._dsn = f"postgresql://{user}:{password}@{host}:{port}/{database}"

        self._pool: Optional[asyncpg.Pool] = None
        self.table_name = table_name
        self.kb_id = kb_id
        self.embedding_dim = embedding_dim  # optional hint to create vector column

    async def _ensure_pool(self):
        if self._pool is None:
            self._pool = await asyncpg.create_pool(dsn=self._dsn, min_size=1, max_size=5)

    async def _bootstrap(self):
        await self._ensure_pool()
        async with self._pool.acquire() as conn:
            try:
                await conn.execute("CREATE EXTENSION IF NOT EXISTS vector;")
            except Exception as e:
                logger.warning(f"Could not ensure pgvector extension: {e}")

            # Create table
            # Use cosine ops; store metadata as JSONB
            vec_dim_clause = f"({self.embedding_dim})" if self.embedding_dim else ""
            await conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self.table_name} (
                    id TEXT PRIMARY KEY,
                    kb_id TEXT,
                    content TEXT,
                    metadata JSONB,
                    embedding VECTOR{vec_dim_clause}
                );
                """
            )

            # Useful indexes
            await conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_kb ON {self.table_name}(kb_id);")
            await conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_meta ON {self.table_name} USING GIN (metadata);")
            # IVF index for faster ANN (requires vectors inserted and lists parameter)
            try:
                await conn.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_emb_ivf ON {self.table_name} USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);"
                )
            except Exception:
                # If ivfflat not available or no permissions, skip silently
                pass

            # Rebuild BM25 corpus from DB
            await self._rebuild_bm25_from_pg(conn)

    async def add_documents(self, documents: List[Document], embeddings: List[List[float]]):
        if not documents:
            return
        if len(documents) != len(embeddings):
            raise IndexingError(message="Document and embedding count mismatch", document_count=len(documents), details={})

        await self._bootstrap()
        records = []
        for doc, emb in zip(documents, embeddings):
            records.append((doc.id, self.kb_id or "", doc.content, json.dumps(doc.metadata or {}), emb))

        async with self._pool.acquire() as conn:
            # Prepare statement with parameterized embedding
            # Upsert by id
            await conn.executemany(
                f"""
                INSERT INTO {self.table_name} (id, kb_id, content, metadata, embedding)
                VALUES ($1, $2, $3, $4::jsonb, $5)
                ON CONFLICT (id) DO UPDATE SET
                    kb_id = EXCLUDED.kb_id,
                    content = EXCLUDED.content,
                    metadata = EXCLUDED.metadata,
                    embedding = EXCLUDED.embedding
                ;
                """,
                records,
            )

        # Update BM25 in-memory corpus
        self.add_documents_to_bm25(documents)

    async def _semantic_search(
        self,
        query_embedding: List[float],
        top_k: int,
        threshold: float,
        metadata_filters: Optional[Dict] = None,
        filters_sql: Optional[str] = None,
    ) -> List[Tuple[Document, float]]:
        await self._bootstrap()
        where_clause, params = self._compile_filters(metadata_filters)
        # Optional raw SQL filter (sanitized)
        if filters_sql:
            fs = filters_sql.strip()
            fs_l = fs.lower()
            # Basic sanitation: block dangerous tokens
            if any(tok in fs_l for tok in [';',' drop ',' delete ',' update ',' insert ','--','/*','*/']):
                logger.warning("filters_sql rejected due to potentially unsafe content")
                fs = ""
            if fs:
                where_clause = f"({where_clause}) AND ({fs})" if where_clause else fs
        if self.kb_id:
            where_clause = f"(kb_id = $1) AND ({where_clause})" if where_clause else "kb_id = $1"
            params = [self.kb_id] + params

        # Cosine distance ordering
        sql = (
            f"SELECT id, content, metadata, 1 - (embedding <=> $${{emb}}$$) AS similarity "
            f"FROM {self.table_name} "
        )
        if where_clause:
            sql += f"WHERE {where_clause} "
        sql += "ORDER BY embedding <-> $${emb}$$ LIMIT $${limit}$$"

        # asyncpg does not natively support vector param; we pass as list and rely on pgvector codec
        results: List[Tuple[Document, float]] = []
        async with self._pool.acquire() as conn:
            try:
                # Build dynamic query with proper bind positions
                # We'll append embedding and limit at the end
                bind_params = list(params)
                bind_params.append(query_embedding)
                bind_params.append(top_k)

                # Replace $${emb}$$ and $${limit}$$ with numbered params
                # Determine next bind positions
                emb_pos = len(params) + 1
                limit_pos = len(params) + 2
                sql_final = sql.replace("$${emb}$$", f"${emb_pos}").replace("$${limit}$$", f"${limit_pos}")

                rows = await conn.fetch(sql_final, *bind_params)
                for row in rows:
                    similarity = float(row["similarity"]) if row["similarity"] is not None else 0.0
                    if similarity >= threshold:
                        md = row["metadata"] or {}
                        if metadata_filters and not self.matches_metadata_filters(md, metadata_filters):
                            continue
                        doc = Document(id=row["id"], content=row["content"], metadata={**md, 'source': 'semantic', 'semantic_score': similarity})
                        results.append((doc, similarity))
            except Exception as e:
                log_and_handle_error(e, {"operation": "semantic_search", "db_type": "pgvector"}, level="warning")
                return []

        return results

    async def search(
        self,
        query_embedding: List[float],
        top_k: int,
        threshold: float,
        query: Optional[str] = None,
        search_type: Literal["semantic", "keyword", "hybrid"] = "semantic",
        context_window: int = 0,
        metadata_filters: Optional[Dict] = None,
        **kwargs,
    ) -> List[Tuple[Document, float]]:
        logger.debug(f"PGVector.search called with search_type='{search_type}', top_k={top_k}")
        return await self.hybrid_search(
            query_embedding=query_embedding,
            query=query or "",
            top_k=top_k,
            threshold=threshold,
            search_type=search_type,
            context_window=context_window,
            metadata_filters=metadata_filters,
            # Pass through filters_sql for semantic stage
            filters_sql=kwargs.get('filters_sql'),
        )

    async def save(self, path: str):
        # No-op: PostgreSQL is persistent
        return

    async def load(self, path: str):
        # On load, ensure pool and rebuild BM25
        await self._bootstrap()

    def index_exists(self, path: str) -> bool:
        # Consider DB always present once configured
        return True

    async def _rebuild_bm25_from_pg(self, conn: asyncpg.Connection):
        try:
            if self.kb_id:
                rows = await conn.fetch(f"SELECT id, content, metadata FROM {self.table_name} WHERE kb_id = $1", self.kb_id)
            else:
                rows = await conn.fetch(f"SELECT id, content, metadata FROM {self.table_name}")
            documents = [Document(id=r["id"], content=r["content"], metadata=r["metadata"] or {}) for r in rows]
            if documents:
                self.add_documents_to_bm25(documents)
        except Exception as e:
            logger.warning(f"Failed to rebuild BM25 from PG: {e}")

    def _compile_filters(self, filters: Optional[Dict[str, Any]]) -> Tuple[str, List[Any]]:
        if not filters:
            return "", []

        clauses: List[str] = []
        params: List[Any] = []

        def add_simple_clause(field: str, value: Any):
            if isinstance(value, dict) and any(op.startswith('$') for op in value.keys()):
                parts = []
                for op, v in value.items():
                    idx_inner = len(params) + 1
                    if op == "$gte":
                        parts.append(f"(metadata->>$${{f}}$$) >= ${idx_inner}")
                    elif op == "$lte":
                        parts.append(f"(metadata->>$${{f}}$$) <= ${idx_inner}")
                    elif op == "$gt":
                        parts.append(f"(metadata->>$${{f}}$$) > ${idx_inner}")
                    elif op == "$lt":
                        parts.append(f"(metadata->>$${{f}}$$) < ${idx_inner}")
                    else:
                        parts.append(f"(metadata->>$${{f}}$$) = ${idx_inner}")
                    params.append(str(v))
                clause = " AND ".join(parts).replace("$${f}$$", field)
                return f"({clause})"
            elif isinstance(value, list):
                # IN list
                placeholders = []
                for v in value:
                    params.append(str(v))
                    placeholders.append(f"${len(params)}")
                return f"(metadata->>$${{f}}$$) IN (" + ", ".join(placeholders) + ")".replace("$${f}$$", field)
            else:
                params.append(str(value))
                return f"(metadata->>$${{f}}$$) = ${len(params)}".replace("$${f}$$", field)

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
            local_clauses: List[str] = []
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


