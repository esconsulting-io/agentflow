"""
Knowledge Base persistence utilities.

This module contains helper functions for KB persistence operations.
The main save/load methods are on KnowledgeBase class directly.
"""

import asyncio
import copy
import hashlib
import json
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from framework.logging.enhanced_logger import get_logger

if TYPE_CHECKING:
    from framework.knowledge.knowledge_base import KnowledgeBase

logger = get_logger()

_WEBSITE_STATUS_SAVE_ATTEMPTS = 3


def _stable_source_config(source_config: dict[str, Any] | None) -> dict[str, Any]:
    config = copy.deepcopy(source_config or {})
    config.pop("needs_reindex", None)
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
    payload = {
        "source_type": kb.source_type,
        "source_paths": list(kb.source_paths or []),
        "chunk_size": kb.chunk_size,
        "overlap_percentage": kb.overlap_percentage,
        "chunking_strategy": kb.chunking_strategy,
        "vector_db_type": kb.vector_db_type,
        "embedder_model": getattr(embedder, "model", None),
        "embedder_dimensions": getattr(embedder, "dimensions", None),
        "enrichment_schema": kb.enrichment_schema.model_dump() if kb.enrichment_schema else None,
        "contextual_model": kb.contextual_model,
        "contextual_mode": kb.contextual_mode,
        "contextual_batch_size": kb.contextual_batch_size,
        "context_max_chars": kb.context_max_chars,
        "multi_vector_fields": kb.multi_vector_fields,
        "default_title_alpha": kb.default_title_alpha,
        "default_field_alphas": kb.default_field_alphas,
        "query_processor_config": kb.query_processor_config,
        "source_config": _stable_source_config(kb.source_config),
        "kb_metadata": kb.kb_metadata,
    }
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
        "chunk_size": kb.chunk_size,
        "overlap_percentage": kb.overlap_percentage,
        "chunking_strategy": kb.chunking_strategy,
        "vector_db_type": kb.vector_db_type,
        "tags": kb.tags,
        "group": kb.group,
        "icon": kb.icon,
        "icon_variant": kb.icon_variant,
        "icon_color": kb.icon_color,
        "animation_type": kb.animation_type,
        "enrichment_schema": kb.enrichment_schema.model_dump() if kb.enrichment_schema else None,
        "contextual_model": kb.contextual_model,
        "contextual_mode": kb.contextual_mode,
        "contextual_batch_size": kb.contextual_batch_size,
        "context_max_chars": kb.context_max_chars,
        "multi_vector_fields": kb.multi_vector_fields,
        "default_title_alpha": kb.default_title_alpha,
        "default_field_alphas": kb.default_field_alphas,
        "reranker_model": kb.reranker_model,
        "reranker_top_n": kb.reranker_top_n,
        "query_processor_config": kb.query_processor_config,
        "source_config": kb.source_config,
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


async def mark_website_processing_status(kb: "KnowledgeBase", status: str, error: str | None = None) -> None:
    """Merge a website ingestion ``processing_status`` (and optional error) into source_config.

    Writes through ``source_config["website"]`` and persists via the KB's own
    ``save_to_database``. On a save failure the in-memory ``source_config`` is
    rolled back to its previous value so the object stays consistent with the row.
    """
    previous_source_config = getattr(kb, "source_config", None)
    source_config = dict(previous_source_config or {})
    website_config = dict(source_config.get("website") or {})
    website_config["processing_status"] = status
    if error:
        website_config["processing_error"] = error
    else:
        website_config.pop("processing_error", None)
    source_config["website"] = website_config
    kb.source_config = source_config
    try:
        await kb.save_to_database()
    except Exception:
        kb.source_config = previous_source_config
        raise


async def save_website_processing_status_best_effort(
    kb: "KnowledgeBase", status: str, error: str | None = None
) -> bool:
    """Persist a website ingestion status with bounded retries; never raise.

    Background ingestion and the stranded-KB reaper both need the failure/completion
    state recorded without letting a transient save error abort their work, so this
    retries a few times and reports success as a bool instead of propagating.
    """
    attempt = 1
    while True:
        try:
            await mark_website_processing_status(kb, status, error)
            return True
        except Exception as e:  # noqa: BLE001 — best-effort status write must not abort the caller
            if attempt == _WEBSITE_STATUS_SAVE_ATTEMPTS:
                logger.error(
                    f"Could not mark website URL KB '{kb.name}' as {status} after "
                    f"{_WEBSITE_STATUS_SAVE_ATTEMPTS} attempts: {e}",
                    exc_info=True,
                )
                return False

            logger.warning(f"Retrying website URL KB '{kb.name}' status update to {status} after error: {e}")
            await asyncio.sleep(0.2 * attempt)
            attempt += 1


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
