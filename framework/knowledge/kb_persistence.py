"""
Knowledge Base persistence utilities.

This module contains helper functions for KB persistence operations.
The main save/load methods are on KnowledgeBase class directly.
"""

import copy
import hashlib
import json
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from framework.knowledge.chunking import (
    ChunkingStrategy,
    chonkie_token_chunking_fingerprint,
    semantic_chunking_fingerprint,
)
from framework.knowledge.processing_status import get_processing_status, with_processing_status
from framework.logging.enhanced_logger import get_logger

if TYPE_CHECKING:
    from framework.knowledge.knowledge_base import KnowledgeBase

logger = get_logger()


def source_kb_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Remove control-plane metadata before chunk enrichment."""
    return {
        key: copy.deepcopy(value)
        for key, value in (metadata or {}).items()
        if key != "managed_by" and not key.startswith("ownership_")
    }


def _stable_source_config(source_config: dict[str, Any] | None) -> dict[str, Any]:
    config = copy.deepcopy(source_config or {})
    config.pop("processing_status", None)
    config.pop("needs_reindex", None)
    config.pop("website_crawl", None)
    website = config.get("website")
    if isinstance(website, dict):
        for volatile_key in (
            "needs_refresh",
            "processing_status",
            "processing_error",
            "refresh_finalization",
            "refresh_required_settings",
            "searchable_index_fingerprint",
            "searchable_index_version",
        ):
            website.pop(volatile_key, None)
    return config


def build_kb_cache_fingerprint(kb: "KnowledgeBase") -> str:
    """Build a stable fingerprint for fields that affect indexed chunks."""
    embedder = getattr(kb, "embedder", None)
    prepared_embedding_model = getattr(kb, "_prepared_embedding_model", None)
    payload = {
        "source_type": kb.source_type,
        # File membership does not change how an existing document is processed.
        # Source completeness is checked separately against indexed identities.
        "source_paths": list(kb.source_paths or []) if kb.source_type in {"website", "url"} else [],
        "chunk_size": kb.chunk_size,
        "overlap_percentage": kb.overlap_percentage,
        "chunking_strategy": kb.chunking_strategy,
        "vector_db_type": kb.vector_db_type,
        "embedder_model": prepared_embedding_model
        or getattr(embedder, "effective_model", getattr(embedder, "model", None)),
        "embedder_dimensions": getattr(embedder, "dimensions", None),
        "enrichment_schema": kb.enrichment_schema.model_dump() if kb.enrichment_schema else None,
        "contextual_model": kb.contextual_model,
        # Contextual retrieval always writes the chunk's ``context`` field; the fingerprint names that output.
        "contextual_mode": "field",
        "contextual_batch_size": kb.contextual_batch_size,
        "context_max_chars": kb.context_max_chars,
        "multi_vector_fields": kb.multi_vector_fields,
        "default_title_alpha": kb.default_title_alpha,
        "default_field_alphas": kb.default_field_alphas,
        "query_processor_config": kb.query_processor_config,
        "source_config": _stable_source_config(kb.source_config),
        # Keep the historical raw-metadata input for cache compatibility.
        # Code-managed KBs have long persisted ``managed_by`` here, so
        # filtering it would invalidate every existing system-KB index.
        "kb_metadata": kb.kb_metadata,
    }
    # Chonkie implementation identity shapes chunks for semantic and token KBs;
    # key it conditionally so unrelated KBs stay stable across upgrades.
    chunking_strategy = kb._create_chunking_config().strategy
    if chunking_strategy is ChunkingStrategy.SEMANTIC:
        payload["semantic_chunking"] = semantic_chunking_fingerprint()
    elif chunking_strategy is ChunkingStrategy.TOKEN:
        payload["token_chunking"] = chonkie_token_chunking_fingerprint()
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def build_kb_config_dict(kb: "KnowledgeBase") -> dict[str, Any]:
    """
    Build the configuration dictionary for database storage.

    This is used by KnowledgeBase.save_to_database() to serialize
    the KB configuration for PostgreSQL storage.

    Args:
        kb: The KnowledgeBase instance to serialize

    Returns:
        Dictionary of configuration values
    """
    config = {
        "tenant": kb._tenant,
        "source_type": kb.source_type,
        "source_paths": list(kb.source_paths or []),
        "chunkless_source_paths": sorted(kb._chunkless_source_paths),
        "chunk_size": kb.chunk_size,
        "overlap_percentage": kb.overlap_percentage,
        "chunking_strategy": kb.chunking_strategy,
        "embedding_model": kb.embedding_model,
        "vector_db_type": kb.vector_db_type,
        "tags": kb.tags,
        "group": kb.group,
        "icon": kb.icon,
        "icon_variant": kb.icon_variant,
        "icon_color": kb.icon_color,
        "animation_type": kb.animation_type,
        "enrichment_schema": kb.enrichment_schema.model_dump() if kb.enrichment_schema else None,
        "contextual_model": kb.contextual_model,
        "contextual_batch_size": kb.contextual_batch_size,
        "context_max_chars": kb.context_max_chars,
        "multi_vector_fields": kb.multi_vector_fields,
        "default_title_alpha": kb.default_title_alpha,
        "default_field_alphas": kb.default_field_alphas,
        "reranker_model": kb.reranker_model,
        "reranker_top_n": kb.reranker_top_n,
        "query_processor_config": kb.query_processor_config,
        "source_config": with_processing_status(kb.source_config, get_processing_status(kb.source_config)),
        "cache_fingerprint": build_kb_cache_fingerprint(kb),
    }
    if kb.source_type in {"url", "website"} and kb.source_paths:
        config["source_paths"] = kb.source_paths
    return config


async def update_kb_description(kb_id: str, description: str) -> None:
    """Persist a freshly generated KB description without rewriting the full row.

    The create-from-files path moves description generation off the request
    critical path; the detached task uses this to write the result back when
    the LLM call eventually returns. Targeted UPDATE so a concurrent
    ``save_to_database`` rebuild can't clobber it with a stale full-row
    snapshot.
    """
    from framework.database.connection import get_database
    from framework.database.migration_models import KnowledgeBaseModel

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.update(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_id).values(description=description)
        )
        await session.commit()


async def mark_enrichment_completed(kb_id: str, completed_at: Any) -> None:
    """Set ``enrichment_completed_at`` on a single KB row without rewriting siblings.

    Used after ``build_or_load`` ran chunk enrichment. A targeted UPDATE
    avoids the race where a concurrent ``update_kb_description`` write is
    overwritten by a full-row save that snapshots an older description.
    """
    from framework.database.connection import get_database
    from framework.database.migration_models import KnowledgeBaseModel

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.update(KnowledgeBaseModel)
            .where(KnowledgeBaseModel.id == kb_id)
            .values(enrichment_completed_at=completed_at)
        )
        await session.commit()
