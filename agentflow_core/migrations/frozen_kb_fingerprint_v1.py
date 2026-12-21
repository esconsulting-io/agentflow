"""Frozen reproduction of the knowledge-base cache fingerprint the runtime computed before revision 0367.

Revisions 0366 and 0367 compare stored fingerprints with the value the runtime of their time computed for a stored
config. That runtime built a ``KnowledgeBase`` from the row, normalised its settings, and hashed the payload below.
This module reproduces that payload from the stored config, the row's ``extra_metadata`` and the embedding model the
runtime resolved, without constructing a ``KnowledgeBase``, so later runtime changes cannot change what these
revisions compute.

Chunker strategy defaults and engine identities are pinned to this reviewed execution snapshot.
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


# Reviewed execution snapshot: changing current runtime/YAML/engine defaults cannot change this migration.
_DEFAULT_STRATEGIES = {
    "code": "code",
    "csv": "character",
    "docx": "recursive",
    "excel": "recursive",
    "file": "recursive",
    "html": "html",
    "json": "json",
    "markdown": "markdown",
    "pdf": "recursive",
    "powerpoint": "recursive",
    "text": "recursive",
    "website": "recursive",
    "yaml": "recursive",
}
_SEMANTIC_IDENTITY = {
    "chonkie": "1.7.0",
    "min_characters_per_sentence": 24,
    "min_sentences_per_chunk": 1,
    "model": "minishlab/potion-base-32M",
    "revision": "1e5a03f8eeb2c98b928fbbd846f22f816360919f",
    "similarity_window": 3,
    "skip_window": 0,
    "threshold": 0.8,
}
_TOKEN_IDENTITY = {"chonkie": "1.7.0"}
_STRATEGIES = ("recursive", "character", "markdown", "html", "code", "json", "token", "semantic")


def chunker_identity(source_type: str, chunk_size: Any, overlap: Any, chunking_strategy: Any) -> dict[str, Any]:  # noqa: ARG001
    # The original resolver copies size/overlap without validation; only the selected strategy shapes this identity.
    if source_type not in _DEFAULT_STRATEGIES:
        raise ValueError(f"No chunking configuration for document type '{source_type}'")
    strategy = chunking_strategy if chunking_strategy in _STRATEGIES else _DEFAULT_STRATEGIES[source_type]
    if strategy == "semantic":
        return {"semantic_chunking": copy.deepcopy(_SEMANTIC_IDENTITY)}
    if strategy == "token":
        return {"token_chunking": dict(_TOKEN_IDENTITY)}
    return {}


def _enrichment_dump(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        from migrations.frozen_enrichment_model_v1 import EnrichmentSchema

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
