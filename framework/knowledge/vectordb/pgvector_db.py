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

import datetime
import json
import os
from typing import Any, Literal

import asyncpg

from framework.knowledge.base import BaseVectorDB, Document
from framework.knowledge.exceptions import (
    IndexingError,
    log_and_handle_error,
)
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
        content_type: str = "general",
        fusion_strategy: str = "rrf",
        embedding_dim: int | None = None,
        additional_vector_fields: list[str] | None = None,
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

        self._pool: asyncpg.Pool | None = None
        self.table_name = table_name
        self.kb_id = kb_id
        self.embedding_dim = embedding_dim  # optional hint to create vector column
        self.additional_vector_fields = additional_vector_fields or []

        # Register with resource manager
        from framework.knowledge.internals.resource_utils import resource_manager

        resource_manager.register_resource("pgvector_db", self)

    async def _ensure_pool(self):
        if self._pool is None:
            self._pool = await asyncpg.create_pool(
                dsn=self._dsn, min_size=1, max_size=5
            )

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
            await conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_kb ON {self.table_name}(kb_id);"
            )
            await conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{self.table_name}_meta ON {self.table_name} USING GIN (metadata);"
            )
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
                    await conn.execute(
                        f"ALTER TABLE {self.table_name} ADD COLUMN IF NOT EXISTS {col} VECTOR{vec_dim_clause};"
                    )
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
        records = []
        for i, (doc, emb) in enumerate(zip(documents, embeddings, strict=False)):
            md = doc.metadata or {}
            # Normalize metadata to a JSON-serializable dict
            # Prefer flattened mapping so custom fields are top-level (for filters_sql)
            if hasattr(md, "_to_mapping"):
                md = md._to_mapping()
            elif hasattr(md, "model_dump"):
                md = md.model_dump()
            elif not isinstance(md, dict):
                md = dict(md)
            # If title_embeddings provided, add a flag in metadata to indicate presence
            if title_embeddings is not None and i < len(title_embeddings):
                md = {**md, "has_title_embedding": True}

            def _json_default(o):
                if isinstance(o, (datetime.datetime, datetime.date)):
                    return o.isoformat()
                if isinstance(o, set):
                    return list(o)
                # Last resort: string cast to avoid failures
                return str(o)

            # Convert embedding list to pgvector literal string, to avoid driver codec issues
            emb_vec = "[" + ", ".join(str(float(x)) for x in emb) + "]"
            records.append(
                (
                    doc.id,
                    self.kb_id or "",
                    doc.content,
                    json.dumps(md, default=_json_default),
                    emb_vec,
                )
            )

        async with self._pool.acquire() as conn:
            # Prepare statement with parameterized embedding
            # Upsert by id
            await conn.executemany(
                f"""
                INSERT INTO {self.table_name} (id, kb_id, content, metadata, embedding)
                VALUES ($1, $2, $3, $4::jsonb, $5::vector)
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
            if title_embeddings is not None and any(
                f in (self.additional_vector_fields or [])
                for f in ["title", "section_title"]
            ):
                col = (
                    "title_embedding"
                    if "title" in self.additional_vector_fields
                    else (
                        "section_title_embedding"
                        if "section_title" in self.additional_vector_fields
                        else None
                    )
                )
                if col:
                    updates = []
                    for doc, emb in zip(documents, title_embeddings, strict=False):
                        updates.append((doc.id, emb))
                    try:
                        # Ensure we cast to vector explicitly
                        updates_vec = [
                            (doc_id, "[" + ", ".join(str(float(x)) for x in vec) + "]")
                            for doc_id, vec in updates
                        ]
                        await conn.executemany(
                            f"UPDATE {self.table_name} SET {col} = $2::vector WHERE id = $1;",
                            updates_vec,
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
                    for doc, emb in zip(documents, embs, strict=False):
                        updates.append((doc.id, emb))
                    try:
                        updates_vec = [
                            (doc_id, "[" + ", ".join(str(float(x)) for x in vec) + "]")
                            for doc_id, vec in updates
                        ]
                        await conn.executemany(
                            f"UPDATE {self.table_name} SET {col} = $2::vector WHERE id = $1;",
                            updates_vec,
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
        query_embedding: list[float],
        top_k: int,
        threshold: float,
        metadata_filters: dict | None = None,
        filters_sql: str | None = None,
        title_alpha: float | None = None,
        field_alphas: dict[str, float] | None = None,
        query_title_embedding: list[float] | None = None,
        query_field_embeddings: dict[str, list[float]] | None = None,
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
        local_field_alphas = dict(field_alphas or {})
        total_extra = local_title_alpha + sum(v for v in local_field_alphas.values())
        body_weight = max(0.0, 1.0 - total_extra)

        # Compose SELECT with dynamic similarity blend
        # Normalize cosine distance [0,2] to similarity [0,1]
        select_parts = [
            "(1 - (embedding <=> $${emb_body}$$::vector) / 2.0) * $${w_body}$$"
        ]
        bind_vectors: list[tuple[str, list[float]]] = [("emb_body", query_embedding)]
        bind_weights: list[tuple[str, float]] = [("w_body", body_weight)]

        if local_title_alpha > 0.0 and (
            "title" in (self.additional_vector_fields or [])
            or "section_title" in (self.additional_vector_fields or [])
        ):
            title_col = (
                "title_embedding"
                if "title" in (self.additional_vector_fields or [])
                else "section_title_embedding"
            )
            select_parts.append(
                f"COALESCE((1 - ({title_col} <=> $${{emb_title}}$$::vector) / 2.0), 0) * $${{w_title}}$$"
            )
            bind_vectors.append(("emb_title", query_title_embedding or query_embedding))
            bind_weights.append(("w_title", local_title_alpha))

        for field, alpha in local_field_alphas.items():
            if field not in (self.additional_vector_fields or []):
                continue
            col = (
                f"{field}_embedding"
                if field not in ("title", "section_title")
                else (
                    "title_embedding" if field == "title" else "section_title_embedding"
                )
            )
            key_vec = f"emb_{field}"
            key_w = f"w_{field}"
            select_parts.append(
                f"COALESCE((1 - ({col} <=> $${{{key_vec}}}$$::vector) / 2.0), 0) * $${{{key_w}}}$$"
            )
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

                rows = await conn.fetch(sql_final, *bind_params)
                for row in rows:
                    similarity = (
                        float(row["similarity"])
                        if row["similarity"] is not None
                        else 0.0
                    )
                    if similarity >= threshold:
                        # Ensure metadata is a dict (jsonb comes back as str if casted inadvertently)
                        md_raw = row["metadata"]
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
                        if metadata_filters and not self.matches_metadata_filters(
                            md, metadata_filters
                        ):
                            continue
                        doc = Document(
                            id=row["id"],
                            content=row["content"],
                            metadata={
                                **md,
                                "source": "semantic",
                                "semantic_score": similarity,
                            },
                        )
                        results.append((doc, similarity))
            except Exception as e:
                log_and_handle_error(
                    e,
                    {"operation": "semantic_search", "db_type": "pgvector"},
                    level="warning",
                )
                return []

        return results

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
            where_clause = (
                f"(kb_id = ${kb_pos}) AND ({where_clause})"
                if where_clause
                else f"kb_id = ${kb_pos}"
            )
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
                vec_literal = (
                    "[" + ", ".join(str(float(x)) for x in query_embedding) + "]"
                )
                bind_params.append(vec_literal)
                emb_pos = len(bind_params)
                bind_params.append(top_k)
                limit_pos = len(bind_params)

                # Replace placeholders
                sql_final = sql.replace("$${emb}$$", f"${emb_pos}").replace(
                    "$${limit}$$", f"${limit_pos}"
                )
                rows = await conn.fetch(sql_final, *bind_params)
                for row in rows:
                    sim = (
                        float(row["similarity"])
                        if row["similarity"] is not None
                        else 0.0
                    )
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
                    row = await conn.fetchrow(
                        f"SELECT COUNT(*) AS c FROM {self.table_name}"
                    )
                return int(row["c"]) if row and row["c"] is not None else 0
            except Exception as e:
                logger.warning(f"PG document_count failed: {e}")
                return 0

    async def _create_document_from_id(self, doc_id: str) -> Document:
        await self._bootstrap()
        async with self._pool.acquire() as conn:
            try:
                if self.kb_id:
                    row = await conn.fetchrow(
                        f"SELECT id, content, metadata FROM {self.table_name} WHERE id = $1 AND kb_id = $2",
                        doc_id,
                        self.kb_id,
                    )
                else:
                    row = await conn.fetchrow(
                        f"SELECT id, content, metadata FROM {self.table_name} WHERE id = $1",
                        doc_id,
                    )
                if not row:
                    return None  # type: ignore
                md_raw = row["metadata"]
                if isinstance(md_raw, str):
                    try:
                        md = json.loads(md_raw)
                    except Exception:
                        md = {}
                else:
                    md = md_raw or {}
                if isinstance(md, dict) and isinstance(md.get("custom"), dict):
                    md = {**md, **md["custom"]}
                return Document(id=row["id"], content=row["content"], metadata=md)
            except Exception:
                return None  # type: ignore

    async def search(
        self,
        query_embedding: list[float],
        top_k: int,
        threshold: float,
        query: str | None = None,
        search_type: Literal["semantic", "keyword", "hybrid"] = "semantic",
        context_window: int = 0,
        metadata_filters: dict | None = None,
        **kwargs,
    ) -> list[tuple[Document, float]]:
        logger.debug(
            f"PGVector.search called with search_type='{search_type}', top_k={top_k}"
        )
        return await self.hybrid_search(
            query_embedding=query_embedding,
            query=query or "",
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

    async def save(self, path: str):
        """Create a local marker so higher layers can detect a built index.

        PostgreSQL persistence is in-DB, but we write a tiny marker file under the
        provided cache path so synchronous existence checks can succeed.
        """
        try:
            from pathlib import Path as _Path

            p = _Path(path)
            p.mkdir(parents=True, exist_ok=True)
            marker = p / "built.marker"
            marker.write_text((self.kb_id or ""), encoding="utf-8")
        except Exception:
            # Best-effort only
            pass

    async def load(self, path: str):
        # On load, ensure pool and rebuild BM25
        await self._bootstrap()

    def index_exists(self, path: str) -> bool:
        """Check for local marker indicating this kb_id has been built.

        This avoids forcing a build when the marker is present, while not
        incorrectly treating missing indexes as present.
        """
        try:
            import os as _os

            marker = _os.path.join(path or "", "built.marker")
            return _os.path.exists(marker)
        except Exception:
            return False

    async def _rebuild_bm25_from_pg(self, conn: asyncpg.Connection):
        try:
            if self.kb_id:
                rows = await conn.fetch(
                    f"SELECT id, content, metadata FROM {self.table_name} WHERE kb_id = $1",
                    self.kb_id,
                )
            else:
                rows = await conn.fetch(
                    f"SELECT id, content, metadata FROM {self.table_name}"
                )
            documents = []
            for r in rows:
                md_raw = r["metadata"]
                if isinstance(md_raw, str):
                    try:
                        md = json.loads(md_raw)
                    except Exception:
                        md = {}
                else:
                    md = md_raw or {}
                documents.append(
                    Document(id=r["id"], content=r["content"], metadata=md)
                )
            if documents:
                self.add_documents_to_bm25(documents)
        except Exception as e:
            logger.warning(f"Failed to rebuild BM25 from PG: {e}")

    def _compile_filters(self, filters: dict[str, Any] | None) -> tuple[str, list[Any]]:
        if not filters:
            return "", []

        clauses: list[str] = []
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

            if isinstance(value, dict) and any(
                op.startswith("$") for op in value.keys()
            ):
                parts = []
                for op, v in value.items():
                    idx_inner = len(params) + 1
                    if op == "$gte":
                        if is_date_field:
                            parts.append(
                                f"(metadata->> '$${{f}}$$')::date >= ${idx_inner}::date"
                            )
                        else:
                            parts.append(
                                f"(metadata->> '$${{f}}$$') >= ${idx_inner}::text"
                            )
                    elif op == "$lte":
                        if is_date_field:
                            parts.append(
                                f"(metadata->> '$${{f}}$$')::date <= ${idx_inner}::date"
                            )
                        else:
                            parts.append(
                                f"(metadata->> '$${{f}}$$') <= ${idx_inner}::text"
                            )
                    elif op == "$gt":
                        if is_date_field:
                            parts.append(
                                f"(metadata->> '$${{f}}$$')::date > ${idx_inner}::date"
                            )
                        else:
                            parts.append(
                                f"(metadata->> '$${{f}}$$') > ${idx_inner}::text"
                            )
                    elif op == "$lt":
                        if is_date_field:
                            parts.append(
                                f"(metadata->> '$${{f}}$$')::date < ${idx_inner}::date"
                            )
                        else:
                            parts.append(
                                f"(metadata->> '$${{f}}$$') < ${idx_inner}::text"
                            )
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
                return (
                    "(metadata->> '$${f}$$') IN ("
                    + ", ".join(placeholders)
                    + ")".replace("$${f}$$", field)
                )
            else:
                params.append(_to_param(value))
                return f"(metadata->> '$${{f}}$$') = ${len(params)}::text".replace(
                    "$${f}$$", field
                )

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
                    self.kb_id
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
                    self.table_name
                )
                
                pgvector_stats = {
                    "total_documents": doc_count,
                    "kb_id": self.kb_id,
                    "table_name": self.table_name,
                    "embedding_dimension": self.embedding_dim,
                    "additional_vector_fields": self.additional_vector_fields,
                }
                
                if table_info:
                    pgvector_stats.update({
                        "table_size": table_info["size"],
                        "schema": table_info["schemaname"],
                    })
                
        except Exception as e:
            logger.warning(f"Failed to get PGVector stats: {e}")
            pgvector_stats = {
                "total_documents": 0,
                "kb_id": self.kb_id,
                "table_name": self.table_name,
                "error": str(e),
            }

        bm25_stats = self.get_bm25_stats()
        
        return {"database_type": "PGVector", **pgvector_stats, **bm25_stats}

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
