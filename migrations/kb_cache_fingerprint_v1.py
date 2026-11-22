"""Frozen reproduction of the knowledge-base cache fingerprint the runtime computed before revision 0367.

Revisions 0366 and 0367 compare stored fingerprints with the value the runtime of their time computed for a stored
config. That runtime built a ``KnowledgeBase`` from the row, normalised its settings, and hashed the payload below.
This module reproduces that payload from the stored config, the row's ``extra_metadata`` and the embedding model the
runtime resolved, without constructing a ``KnowledgeBase``, so later runtime changes cannot change what these
revisions compute.

The chunker identity keys (``semantic_chunking`` / ``token_chunking``) still come from the installed chunking module,
as they did in the runtime: they name the chonkie release that produced the stored chunks.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

_EMBEDDING_STORAGE_DIMENSION = 1536
_WEBSITE_VOLATILE_KEYS = (
    "needs_refresh",
    "processing_status",
    "processing_error",
    "refresh_finalization",
    "refresh_required_settings",
    "searchable_index_fingerprint",
    "searchable_index_version",
)


def fingerprint_of(payload: dict[str, Any]) -> str:
    """Hash a fingerprint payload the way the runtime stored it."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def stable_source_config(source_config: dict[str, Any] | None) -> dict[str, Any]:
    """``source_config`` without the status and refresh keys that never shaped chunks."""
    config = copy.deepcopy(source_config or {})
    config.pop("processing_status", None)
    config.pop("needs_reindex", None)
    config.pop("website_crawl", None)
    website = config.get("website")
    if isinstance(website, dict):
        for volatile_key in _WEBSITE_VOLATILE_KEYS:
            website.pop(volatile_key, None)
    return config


def chunker_identity(source_type: str, chunk_size: Any, overlap: Any, chunking_strategy: Any) -> dict[str, Any]:
    """The chunker identity key a semantic or token KB adds to its fingerprint; empty for every other strategy."""
    from framework.knowledge.chunking import (
        ChunkingOverrides,
        ChunkingStrategy,
        chonkie_token_chunking_fingerprint,
        resolve_chunking_config,
        semantic_chunking_fingerprint,
    )

    strategy = None
    if chunking_strategy:
        try:
            strategy = ChunkingStrategy(chunking_strategy)
        except ValueError:
            strategy = None
    resolved = resolve_chunking_config(
        source_type, ChunkingOverrides(chunk_size=chunk_size, overlap=overlap, strategy=strategy)
    ).strategy
    if resolved is ChunkingStrategy.SEMANTIC:
        return {"semantic_chunking": semantic_chunking_fingerprint()}
    if resolved is ChunkingStrategy.TOKEN:
        return {"token_chunking": chonkie_token_chunking_fingerprint()}
    return {}


def _enrichment_dump(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        from framework.knowledge.enrichment import EnrichmentSchema

        return EnrichmentSchema.from_dict(value).model_dump()
    if not value:
        return None
    raise ValueError(f"enrichment_schema {value!r} is not an object")


def effective_vector_settings(config: dict[str, Any]) -> tuple[list[str], dict[str, float], Any]:
    """The vector fields, field weights and title weight the runtime loaded from a stored config."""
    fields = list(config.get("multi_vector_fields") or [])
    alphas = config.get("default_field_alphas")
    if alphas is None:
        effective_alphas = {name: 0.05 for name in ("description",) if name in fields}
    else:
        effective_alphas = {
            str(name): float(value)
            for name, value in alphas.items()
            if name in fields and isinstance(value, int | float)
        }
    if config.get("contextual_model") and "context" not in fields:
        fields.append("context")
    title_alpha = config.get("default_title_alpha")
    return fields, effective_alphas, 0.1 if title_alpha is None else title_alpha


def payload(config: dict[str, Any], extra_metadata: dict[str, Any] | None, embedding_model: str) -> dict[str, Any]:
    """The pre-0367 fingerprint payload of a stored config indexed with ``embedding_model``."""
    source_type = config["source_type"]
    source_paths = list(config.get("source_paths") or [])
    fields, field_alphas, title_alpha = effective_vector_settings(config)
    result = {
        "source_type": source_type,
        "source_paths": source_paths if source_type in {"website", "url"} else [],
        "chunk_size": config["chunk_size"],
        "overlap_percentage": config["overlap_percentage"],
        "chunking_strategy": config.get("chunking_strategy"),
        "vector_db_type": config["vector_db_type"],
        "embedder_model": embedding_model,
        "embedder_dimensions": _EMBEDDING_STORAGE_DIMENSION,
        "enrichment_schema": _enrichment_dump(config.get("enrichment_schema")),
        "contextual_model": config.get("contextual_model"),
        "contextual_mode": "field",
        "contextual_batch_size": config["contextual_batch_size"],
        "context_max_chars": config["context_max_chars"],
        "multi_vector_fields": fields,
        "default_title_alpha": title_alpha,
        "default_field_alphas": field_alphas,
        "query_processor_config": dict(config.get("query_processor_config") or {}),
        "source_config": stable_source_config(config.get("source_config")),
        "kb_metadata": dict(extra_metadata or {}),
    }
    result.update(
        chunker_identity(
            source_type, config["chunk_size"], config["overlap_percentage"], config.get("chunking_strategy")
        )
    )
    return result
