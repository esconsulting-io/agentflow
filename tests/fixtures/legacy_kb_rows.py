"""Knowledge-base rows in the shape the runtime stored before revision 0367, for migration tests."""

from __future__ import annotations

import json
from typing import Any
import uuid

import sqlalchemy as sa

from agentflow_core._migration_imports import migration_imports
from agentflow_core.database.connection import get_async_session

with migration_imports():
    from agentflow_core.migrations import kb_cache_fingerprint_v1

DEFAULT_EMBEDDING_MODEL = "openai/text-embedding-3-small"


def legacy_config(**overrides: Any) -> dict[str, Any]:
    """A config as the pre-0367 runtime saved it for a new file KB (``embedding_model`` null), before fingerprinting."""
    config: dict[str, Any] = {
        "tenant": "legacy-tenant",
        "source_type": "file",
        "source_paths": [],
        "chunkless_source_paths": [],
        "chunk_size": None,
        "overlap_percentage": 0.15,
        "chunking_strategy": None,
        "embedding_model": None,
        "vector_db_type": "pgvector",
        "tags": [],
        "group": "Knowledge Bases",
        "icon": "database",
        "icon_variant": "outline",
        "icon_color": "blue",
        "animation_type": "none",
        "enrichment_schema": None,
        "contextual_model": None,
        "contextual_batch_size": 10,
        "context_max_chars": 320,
        "multi_vector_fields": [],
        "default_title_alpha": 0.1,
        "default_field_alphas": {},
        "reranker_model": None,
        "reranker_top_n": 10,
        "query_processor_config": {},
        "source_config": {"processing_status": "ready"},
    }
    config.update(overrides)
    return config


@migration_imports()
def legacy_fingerprint(
    config: dict[str, Any], model: str = DEFAULT_EMBEDDING_MODEL, extra_metadata: dict[str, Any] | None = None
) -> str:
    """The fingerprint the pre-0367 runtime computed for ``config`` embedded with ``model``."""
    return kb_cache_fingerprint_v1.fingerprint_of(kb_cache_fingerprint_v1.payload(config, extra_metadata, model))


async def insert_legacy_kb(
    config: dict[str, Any], *, name: str | None = None, extra_metadata: dict[str, Any] | None = None
) -> str:
    """Insert a published KB row holding ``config`` verbatim; returns its id."""
    kb_id = str(uuid.uuid4())
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO knowledge_bases (id, name, description, is_public, config, s3_bucket, s3_prefix, "
                "extra_metadata, published_at, created_at, updated_at) VALUES (:id, :name, 'Legacy fixture', "
                "false, CAST(:config AS jsonb), 'bucket', :prefix, CAST(:metadata AS jsonb), now(), now(), now())"
            ),
            {
                "id": kb_id,
                "name": name or f"legacy-{kb_id[:8]}",
                "config": json.dumps(config),
                "prefix": f"knowledge_bases/{kb_id}/",
                "metadata": json.dumps(extra_metadata or {}),
            },
        )
    return kb_id


async def insert_legacy_chunk(kb_id: str, index: int, fingerprint: str | None, *, embedding: str | None = None) -> None:
    """One indexed chunk of document ``doc-<index>``; ``fingerprint`` ``None`` stores a chunk without one."""
    document_id = f"doc-{index}"
    s3_key = f"knowledge_bases/{kb_id}/{document_id}.md"
    metadata: dict[str, Any] = {"document_id": document_id}
    if fingerprint is not None:
        metadata["kb_cache_fingerprint"] = fingerprint
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO kb_documents (id, kb_id, document_id, chunk_index, content, chunk_metadata, embedding, "
                "embedding_model, source_file, s3_key, file_hash) VALUES (:id, :kb_id, :document_id, 0, :content, "
                "CAST(:metadata AS jsonb), CAST(:embedding AS vector), :embedding_model, :s3_key, :s3_key, :file_hash)"
            ),
            {
                "id": f"{kb_id}:{document_id}:0",
                "kb_id": kb_id,
                "document_id": document_id,
                "content": f"chunk {index}",
                "metadata": json.dumps(metadata),
                "embedding": embedding or "[" + ",".join(["0.01"] * 1536) + "]",
                "s3_key": s3_key,
                "file_hash": "0" * 64,
                "embedding_model": DEFAULT_EMBEDDING_MODEL,
            },
        )
