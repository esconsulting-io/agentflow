"""Tenant ``kb_documents`` helpers for vector-store integration tests."""

from __future__ import annotations

import uuid

from framework.database.connection import _build_tenant_database_url, resolved_tenant_name, tenant_asyncpg_connection
from framework.knowledge.base import Document
from framework.knowledge.vectordb.reads import chunk_metadata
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
