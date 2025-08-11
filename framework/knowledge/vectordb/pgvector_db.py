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
        additional_vector_fields: Optional[List[str]] = None,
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
        self.additional_vector_fields = additional_vector_fields or []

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

            # Create additional vector columns for configured fields
            for field in set(self.additional_vector_fields or []):
                col = f"{field}_embedding"
                try:
                    await conn.execute(f"ALTER TABLE {self.table_name} ADD COLUMN IF NOT EXISTS {col} VECTOR{vec_dim_clause};")
                except Exception:
                    pass
                try:
                    await conn.execute(
                        f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_{field}_ivf ON {self.table_name} USING ivfflat ({col} vector_cosine_ops) WITH (lists = 100);"
                    )
                except Exception:
                    pass

            # Rebuild BM25 corpus from DB
            await self._rebuild_bm25_from_pg(conn)

    async def add_documents(self, documents: List[Document], embeddings: List[List[float]], title_embeddings: Optional[List[List[float]]] = None, additional_field_embeddings: Optional[Dict[str, List[List[float]]]] = None):
        if not documents:
            return
        if len(documents) != len(embeddings):
            raise IndexingError(message="Document and embedding count mismatch", document_count=len(documents), details={})

        await self._bootstrap()
        records = []
        for i, (doc, emb) in enumerate(zip(documents, embeddings)):
            md = doc.metadata or {}
            # If title_embeddings provided, add a flag in metadata to indicate presence
            if title_embeddings is not None and i < len(title_embeddings):
                md = {**md, "has_title_embedding": True}
            records.append((doc.id, self.kb_id or "", doc.content, json.dumps(md), emb))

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

            # Update optional title embedding column if present/configured
            if title_embeddings is not None and any(f in (self.additional_vector_fields or []) for f in ["title", "section_title"]):
                col = "title_embedding" if "title" in self.additional_vector_fields else ("section_title_embedding" if "section_title" in self.additional_vector_fields else None)
                if col:
                    updates = []
                    for doc, emb in zip(documents, title_embeddings):
                        updates.append((doc.id, emb))
                    try:
                        await conn.executemany(
                            f"UPDATE {self.table_name} SET {col} = $2 WHERE id = $1;",
                            updates,
                        )
                    except Exception:
                        pass

            # Update generic additional field embeddings
            if additional_field_embeddings:
                for field, embs in additional_field_embeddings.items():
                    if field not in (self.additional_vector_fields or []):
                        continue
                    col = f"{field}_embedding"
                    updates = []
                    for doc, emb in zip(documents, embs):
                        updates.append((doc.id, emb))
                    try:
                        await conn.executemany(
                            f"UPDATE {self.table_name} SET {col} = $2 WHERE id = $1;",
                            updates,
                        )
                    except Exception:
                        pass

            # Future: if configured, ensure additional vector columns exist and update them
            # For now, we do not mutate schema automatically to avoid breaking changes
            # We leave breadcrumbs in metadata (has_title_embedding) already added above

        # Update BM25 in-memory corpus
        self.add_documents_to_bm25(documents)

    async def _semantic_search(
        self,
        query_embedding: List[float],
        top_k: int,
        threshold: float,
        metadata_filters: Optional[Dict] = None,
        filters_sql: Optional[str] = None,
        title_alpha: Optional[float] = None,
        field_alphas: Optional[Dict[str, float]] = None,
        query_title_embedding: Optional[List[float]] = None,
        query_field_embeddings: Optional[Dict[str, List[float]]] = None,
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

        # Build fully in-SQL blended similarity with optional additional vector fields
        # weights: body_w + title_alpha + sum(field_alphas) = 1 (normalize if needed)
        local_title_alpha = float(title_alpha) if title_alpha is not None else 0.0
        local_field_alphas = dict(field_alphas or {})
        total_extra = local_title_alpha + sum(v for v in local_field_alphas.values())
        body_weight = max(0.0, 1.0 - total_extra)

        # Compose SELECT with dynamic similarity blend
        select_parts = ["1 - (embedding <=> $${emb_body}$$) * $${w_body}$$"]
        bind_vectors = [("emb_body", query_embedding)]
        bind_weights = [("w_body", body_weight)]

        if local_title_alpha > 0.0 and ("title" in (self.additional_vector_fields or []) or "section_title" in (self.additional_vector_fields or [])):
            title_col = "title_embedding" if "title" in self.additional_vector_fields else "section_title_embedding"
            select_parts.append(f"COALESCE(1 - ({title_col} <=> $${{emb_title}}$$), 0) * $${{w_title}}$$")
            bind_vectors.append(("emb_title", query_title_embedding or query_embedding))
            bind_weights.append(("w_title", local_title_alpha))

        for field, alpha in local_field_alphas.items():
            if field not in (self.additional_vector_fields or []):
                continue
            col = f"{field}_embedding" if field not in ("title", "section_title") else ("title_embedding" if field == "title" else "section_title_embedding")
            key_vec = f"emb_{field}"
            key_w = f"w_{field}"
            select_parts.append(f"COALESCE(1 - ({col} <=> $${{{key_vec}}}$$), 0) * $${{{key_w}}}$$")
            qv = (query_field_embeddings or {}).get(field) or query_embedding
            bind_vectors.append((key_vec, qv))
            bind_weights.append((key_w, float(alpha)))

        blended_expr = " + ".join(select_parts)
        sql = (
            f"SELECT id, content, metadata, ({blended_expr}) AS similarity "
            f"FROM {self.table_name} "
        )
        if where_clause:
            sql += f"WHERE {where_clause} "
        # Order by descending blended similarity
        sql += "ORDER BY similarity DESC NULLS LAST LIMIT $${limit}$$"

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

    async def get_field_scores(
        self,
        field: str,
        query_embedding: List[float],
        top_k: int,
        metadata_filters: Optional[Dict] = None,
        filters_sql: Optional[str] = None,
    ) -> Dict[str, float]:
        """Return per-doc similarity scores for a specific field's embedding column if present."""
        await self._bootstrap()
        col = f"{field}_embedding" if field not in ("title", "section_title") else ("title_embedding" if field == "title" else "section_title_embedding")
        where_clause, params = self._compile_filters(metadata_filters)
        if filters_sql:
            fs = filters_sql.strip()
            fs_l = fs.lower()
            if any(tok in fs_l for tok in [';',' drop ',' delete ',' update ',' insert ','--','/*','*/']):
                fs = ""
            if fs:
                where_clause = f"({where_clause}) AND ({fs})" if where_clause else fs
        if self.kb_id:
            where_clause = f"(kb_id = $1) AND ({where_clause})" if where_clause else "kb_id = $1"
            params = [self.kb_id] + params

        sql = f"SELECT id, 1 - ({col} <=> $${{emb}}$$) AS similarity FROM {self.table_name} "
        if where_clause:
            sql += f"WHERE {where_clause} "
        sql += f"ORDER BY {col} <-> $${{emb}}$$ NULLS LAST LIMIT $${{limit}}$$"
        results: Dict[str, float] = {}
        async with self._pool.acquire() as conn:
            try:
                bind_params = list(params)
                # Bind vectors
                vec_positions = {}
                for name, vec in bind_vectors:
                    bind_params.append(vec)
                    vec_positions[name] = len(bind_params)
                # Bind weights
                weight_positions = {}
                for name, w in bind_weights:
                    bind_params.append(w)
                    weight_positions[name] = len(bind_params)
                # Bind limit
                bind_params.append(top_k)
                limit_pos = len(bind_params)

                # Replace placeholders
                sql_final = sql
                for name, pos in vec_positions.items():
                    sql_final = sql_final.replace(f"$${{{name}}}$$", f"${pos}")
                for name, pos in weight_positions.items():
                    sql_final = sql_final.replace(f"$${{{name}}}$$", f"${pos}")
                sql_final = sql_final.replace("$${limit}$$", f"${limit_pos}")
                rows = await conn.fetch(sql_final, *bind_params)
                for row in rows:
                    sim = float(row["similarity"]) if row["similarity"] is not None else 0.0
                    if sim > 0.0:
                        results[row["id"]] = sim
            except Exception as e:
                logger.warning(f"PG get_field_scores failed for field={field}: {e}")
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
            alpha=kwargs.get('alpha'),
            rrf_k=kwargs.get('rrf_k'),
            freshness_boost=kwargs.get('freshness_boost'),
            freshness_half_life_days=kwargs.get('freshness_half_life_days'),
            title_alpha=kwargs.get('title_alpha'),
            query_title_embedding=kwargs.get('query_title_embedding'),
            field_alphas=kwargs.get('field_alphas'),
            query_field_embeddings=kwargs.get('query_field_embeddings'),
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


