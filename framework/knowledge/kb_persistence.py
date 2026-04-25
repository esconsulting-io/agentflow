"""
Knowledge Base persistence utilities.

This module contains helper functions for KB persistence operations.
The main save/load methods are on KnowledgeBase class directly.
"""

from typing import TYPE_CHECKING, Any

from framework.logging.enhanced_logger import get_logger

if TYPE_CHECKING:
    from framework.knowledge.knowledge_base import KnowledgeBase

logger = get_logger()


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
    }
    if kb.source_type in {"url", "website"} and kb.source_paths:
        config["source_paths"] = kb.source_paths
    return config
