"""Tenant ``kb_documents`` helpers for vector-store integration tests."""

from __future__ import annotations

from typing import Any, Literal
import uuid

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.database.connection import (
    _build_tenant_database_url,
    resolved_tenant_name,
    tenant_asyncpg_connection,
)
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.vectordb.pgvector_db import ChunkSearchTarget, PGVectorDB, search_chunks
from agentflow_core.knowledge.vectordb.reads import chunk_metadata
from tests.fixtures.knowledge_bases import make_knowledge_base


async def new_knowledge_base_id(tenant: str, *, name: str = "vector-store") -> str:
    """Persist an empty KB row in ``tenant`` so chunks can reference it."""
    kb = make_knowledge_base(name=f"{name}-{uuid.uuid4()}", description="Vector store fixture", tenant=tenant)
    await kb.save_to_database()
    return kb.id


def tenant_asyncpg_dsn() -> str:
    """The current tenant's DSN for a second, independently held asyncpg connection."""
    tenant = resolved_tenant_name()
    if tenant is None:
        raise RuntimeError("A tenant context is required for a tenant connection")
    return _build_tenant_database_url(tenant).replace("postgresql+asyncpg://", "postgresql://")


async def document_chunks(kb_id: str, document_id: str) -> list[Document]:
    """One document's stored chunks in ``chunk_index`` order."""
    async with tenant_asyncpg_connection() as conn:
        rows = await conn.fetch(
            "SELECT id, content, chunk_metadata, document_id, chunk_index, source_file, s3_key FROM kb_documents "
            "WHERE kb_id = $1::uuid AND document_id = $2 ORDER BY chunk_index",
            kb_id,
            document_id,
        )
    return [Document(id=row["id"], content=row["content"], metadata=chunk_metadata(row)) for row in rows]


async def ranked_chunks(
    database: PGVectorDB,
    *,
    search_type: Literal["semantic", "keyword"],
    top_k: int,
    query: str = "",
    query_embedding: list[float] | None = None,
    threshold: float = 0.0,
    metadata_filters: dict[str, Any] | None = None,
    title_alpha: float = 0.0,
    field_alphas: dict[str, float] | None = None,
    denied_resource_ids: tuple[str, ...] = (),
) -> list[tuple[Document, float]]:
    """The top ``top_k`` of one KB's single semantic or keyword list from ``search_chunks``."""
    ranked_lists = await search_chunks(
        [
            ChunkSearchTarget(
                kb_id=database.kb_id,
                embedding_space=DEFAULT_EMBEDDING_MODEL,
                query_embeddings=(query_embedding,) if query_embedding is not None else (),
                vector_fields=tuple(database.additional_vector_fields),
                title_alpha=title_alpha,
                field_alphas=field_alphas or {},
                denied_resource_ids=denied_resource_ids,
            )
        ],
        queries=[query],
        search_type=search_type,
        alpha=0.5,
        limit=top_k,
        threshold=threshold,
        metadata_filters=metadata_filters,
    )
    return [item for _branch, results in ranked_lists for item in results][:top_k]


class FixedQueryEmbedder:
    """Embeds every query as one fixed vector, standing in for the paid embedding provider."""

    def __init__(self, vector: list[float]) -> None:
        self.vector = vector

    async def prepare_model(self, _tenant_id: str | None) -> str:
        return DEFAULT_EMBEDDING_MODEL

    async def embed_queries(self, queries: list[str]) -> list[list[float]]:
        return [list(self.vector) for _query in queries]

    async def embed_query(self, _query: str) -> list[float]:
        return list(self.vector)


def searchable_knowledge_base(kb_id: str, *, query_embedding: list[float], **settings: Any) -> KnowledgeBase:
    """An open KB over the stored chunks of ``kb_id`` whose queries embed as ``query_embedding``."""
    kb = make_knowledge_base(name=f"search-{kb_id}", description="Search fixture", kb_id=kb_id, **settings)
    kb._embedder = FixedQueryEmbedder(query_embedding)
    kb._initialized = True
    return kb
