"""Rewrite every knowledge-base config to the exact settings model, pin its embedding model, refingerprint it.

The runtime now parses ``knowledge_bases.config`` exactly (``KnowledgeBaseSettings``): every settings key present,
no other key, each value well formed. Each KB stores the embedding model its chunks use, and the processing
fingerprint hashes indexing inputs only. For each KB row the upgrade:

1. Rewrites the config to the exact shape. ``tenant`` (the tenant is the database), ``vector_db_type`` (one
   backend), a top-level ``needs_reindex`` and any other unknown key are removed. A missing or malformed value
   takes the value the previous runtime used for it (``default_title_alpha`` 0.1, the configured subset of
   ``default_field_alphas``, ``context`` appended for a contextual model, an invalid ``chunking_strategy`` as
   ``null``), or the settings default for a key the previous runtime could not load (it raised on it). Numbers are
   stored with their exact types (floats as floats). A rewritten value that shapes chunks (source type, chunk size,
   overlap, enrichment schema, contextual model, context length) marks the KB for reindex.
2. Pins ``embedding_model``. A stored model is kept. A KB with no model takes the model its chunks were embedded
   with: the previous fingerprint is reproduced for the tenant's enabled embedding models and the platform default
   (``migrations.kb_cache_fingerprint_v1``), and the model is proven when every chunk carries the one fingerprint a
   candidate reproduces. Otherwise (no chunks, chunks without a fingerprint, mixed or unreproducible fingerprints)
   it takes the tenant default (the platform default when the tenant enables it, else its first enabled embedding
   model) and is marked for reindex.
3. Recomputes ``cache_fingerprint`` from the rewritten settings: indexing inputs only, without the ranking weights,
   query-processor config, contextual batch size, the constant contextual mode, ``vector_db_type`` or the raw row
   metadata (the metadata enrichment receives, without ``managed_by`` and ``ownership_*``, stays an input).
4. When the model is pinned (stored or proven) and no chunk-shaping value was rewritten, replaces the previous
   fingerprint with the new one wherever it is stored: chunk metadata (``kb_cache_fingerprint`` and extracted-text
   receipts), ``kb_source_files.processing_fingerprint``, and the config (website index markers). The KB stays
   current and nothing is re-embedded.
5. Marks the KB for reindex (``source_config.needs_reindex``; a website KB also ``website.needs_refresh``) when any
   chunk still does not carry the new fingerprint: chunks without a fingerprint, chunks that were already stale,
   and every case above that is not proven. The runtime no longer stamps fingerprint-less chunks; it treats them
   as stale.

Every write happens in the revision's transaction.

``backward_compatible = False``: the previous release requires ``vector_db_type`` in every config and computes the
previous fingerprint, so it would treat every index as stale. The downgrade restores ``vector_db_type`` so that
release can load the rows; the pinned models, removed keys and recomputed fingerprints stay (that release rebuilds
stale indexes).

Revision ID: 0367_kb_exact_settings
Revises: 0366_kb_fixed_vector_fields
Create Date: 2026-11-22
"""

from __future__ import annotations

import copy
import json
import math
from typing import Any

from alembic import op
import sqlalchemy as sa

from migrations import kb_cache_fingerprint_v1

revision = "0367_kb_exact_settings"
down_revision = "0366_kb_fixed_vector_fields"
branch_labels = None
depends_on = None
backward_compatible = False

_DEFAULT_EMBEDDING_MODEL = "openai/text-embedding-3-small"
_EMBEDDING_STORAGE_DIMENSION = 1536
_SOURCE_TYPES = ("file", "pdf", "docx", "powerpoint", "excel", "website", "url")
_CHUNKING_STRATEGIES = ("recursive", "character", "markdown", "html", "code", "json", "token", "semantic")
_VECTOR_FIELDS = ("title", "description", "context")
_DISPLAY_DEFAULTS = {
    "group": "Knowledge Bases",
    "icon": "database",
    "icon_variant": "outline",
    "icon_color": "blue",
    "animation_type": "none",
}


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, float) and value.is_integer() and value > 0:
        return int(value)
    return None


def _strings(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _optional_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _enrichment_schema(value: Any) -> dict[str, Any] | None:
    from framework.knowledge.enrichment.models import EnrichmentSchema

    return EnrichmentSchema.model_validate(value).model_dump(mode="json")


def _exact_settings(config: dict[str, Any], embedding_model: str) -> tuple[dict[str, Any], list[str]]:
    """The exact settings for a stored config, and the chunk-shaping keys whose value had to be rewritten."""
    rewritten: list[str] = []

    source_type = config.get("source_type")
    if source_type not in _SOURCE_TYPES:
        rewritten.append("source_type")
        source_type = "file"
    source_paths = _strings(config.get("source_paths"))
    if source_paths != (config.get("source_paths") or []) and source_type in {"website", "url"}:
        rewritten.append("source_paths")

    chunk_size = config.get("chunk_size")
    if chunk_size is not None:
        chunk_size = _positive_int(chunk_size)
        if chunk_size is None:
            rewritten.append("chunk_size")
    overlap = config.get("overlap_percentage")
    if _is_number(overlap) and 0.0 <= overlap < 1.0:
        overlap = float(overlap)
    else:
        rewritten.append("overlap_percentage")
        overlap = 0.15
    strategy = config.get("chunking_strategy")
    strategy = strategy if strategy in _CHUNKING_STRATEGIES else None

    enrichment = config.get("enrichment_schema")
    if enrichment:
        try:
            enrichment = _enrichment_schema(enrichment)
        except ValueError:
            rewritten.append("enrichment_schema")
            enrichment = None
    else:
        enrichment = None

    contextual_model = config.get("contextual_model")
    if contextual_model is not None and _optional_string(contextual_model) is None:
        rewritten.append("contextual_model")
    contextual_model = _optional_string(contextual_model)
    context_max_chars = _positive_int(config.get("context_max_chars"))
    if context_max_chars is None:
        rewritten.append("context_max_chars")
        context_max_chars = 320

    loaded_fields, loaded_alphas, title_alpha = kb_cache_fingerprint_v1.effective_vector_settings(
        {**config, "contextual_model": contextual_model}
    )
    fields = [field for field in dict.fromkeys(loaded_fields) if field in _VECTOR_FIELDS]
    alphas = {field: float(alpha) for field, alpha in loaded_alphas.items() if field in fields and _is_number(alpha)}

    settings = {
        "source_type": source_type,
        "source_paths": source_paths,
        "chunkless_source_paths": [
            path for path in _strings(config.get("chunkless_source_paths")) if path in source_paths
        ],
        "chunk_size": chunk_size,
        "overlap_percentage": overlap,
        "chunking_strategy": strategy,
        "embedding_model": embedding_model,
        "tags": _strings(config.get("tags")),
        **{key: _optional_string(config.get(key)) or default for key, default in _DISPLAY_DEFAULTS.items()},
        "enrichment_schema": enrichment,
        "contextual_model": contextual_model,
        "contextual_batch_size": _positive_int(config.get("contextual_batch_size")) or 10,
        "context_max_chars": context_max_chars,
        "multi_vector_fields": fields,
        "default_title_alpha": float(title_alpha) if _is_number(title_alpha) else 0.1,
        "default_field_alphas": alphas,
        "reranker_model": _optional_string(config.get("reranker_model")),
        "reranker_top_n": _positive_int(config.get("reranker_top_n")) or 10,
        "query_processor_config": config.get("query_processor_config")
        if isinstance(config.get("query_processor_config"), dict)
        else {},
        "source_config": copy.deepcopy(config.get("source_config"))
        if isinstance(config.get("source_config"), dict)
        else {},
    }
    return settings, rewritten


def _fingerprint(settings: dict[str, Any], extra_metadata: dict[str, Any] | None) -> str:
    """The processing fingerprint of exact settings: indexing inputs only."""
    source_type = settings["source_type"]
    payload = {
        "source_type": source_type,
        "source_paths": settings["source_paths"] if source_type in {"website", "url"} else [],
        "chunk_size": settings["chunk_size"],
        "overlap_percentage": settings["overlap_percentage"],
        "chunking_strategy": settings["chunking_strategy"],
        "embedding_model": settings["embedding_model"],
        "embedding_dimensions": _EMBEDDING_STORAGE_DIMENSION,
        "enrichment_schema": settings["enrichment_schema"],
        "contextual_model": settings["contextual_model"],
        "context_max_chars": settings["context_max_chars"],
        "multi_vector_fields": settings["multi_vector_fields"],
        "source_config": kb_cache_fingerprint_v1.stable_source_config(settings["source_config"]),
        "chunk_metadata": {
            key: copy.deepcopy(value)
            for key, value in (extra_metadata or {}).items()
            if key != "managed_by" and not key.startswith("ownership_")
        },
        **kb_cache_fingerprint_v1.chunker_identity(
            source_type, settings["chunk_size"], settings["overlap_percentage"], settings["chunking_strategy"]
        ),
    }
    return kb_cache_fingerprint_v1.fingerprint_of(payload)


def _previous_fingerprints(
    config: dict[str, Any], extra_metadata: dict[str, Any] | None, models: list[str]
) -> dict[str, str]:
    """The previous fingerprint of a stored config for each model; empty when the previous runtime could not load it."""
    try:
        return {
            model: kb_cache_fingerprint_v1.fingerprint_of(
                kb_cache_fingerprint_v1.payload(config, extra_metadata, model)
            )
            for model in models
        }
    except (AttributeError, KeyError, TypeError, ValueError):
        return {}


def _tenant_embedding_models(bind: sa.engine.Connection) -> tuple[list[str], str]:
    """The tenant's enabled embedding models (fingerprint candidates) and its default embedding model."""
    enabled = bind.execute(
        sa.text("SELECT llm_enabled_embedding_models FROM tenant_config ORDER BY id LIMIT 1")
    ).scalar_one_or_none()
    enabled_models = [model for model in (enabled or []) if isinstance(model, str) and model]
    default = (
        _DEFAULT_EMBEDDING_MODEL
        if not enabled_models or _DEFAULT_EMBEDDING_MODEL in enabled_models
        else enabled_models[0]
    )
    return list(dict.fromkeys([*enabled_models, _DEFAULT_EMBEDDING_MODEL])), default


def _chunk_fingerprints(bind: sa.engine.Connection, kb_id: Any) -> set[str | None]:
    return {
        row[0]
        for row in bind.execute(
            sa.text("SELECT DISTINCT chunk_metadata->>'kb_cache_fingerprint' FROM kb_documents WHERE kb_id = :kb_id"),
            {"kb_id": kb_id},
        )
    }


def _mark_for_reindex(settings: dict[str, Any]) -> None:
    source_config = settings["source_config"]
    source_config["needs_reindex"] = True
    if settings["source_type"] == "website":
        website = source_config.get("website")
        source_config["website"] = {**(website if isinstance(website, dict) else {}), "needs_refresh": True}


def _rewrite_knowledge_base(
    bind: sa.engine.Connection, row: Any, candidate_models: list[str], default_model: str
) -> None:
    config = row.config if isinstance(row.config, dict) else {}
    stored_model = _optional_string(config.get("embedding_model"))
    chunk_fingerprints = _chunk_fingerprints(bind, row.id)
    previous = _previous_fingerprints(config, row.extra_metadata, [stored_model] if stored_model else candidate_models)

    model = stored_model
    if model is None and len(chunk_fingerprints) == 1:
        (chunk_fingerprint,) = chunk_fingerprints
        model = next((candidate for candidate, value in previous.items() if value == chunk_fingerprint), None)
    model_proven = model is not None
    settings, rewritten = _exact_settings(config, model or default_model)
    fingerprint = _fingerprint(settings, row.extra_metadata)

    replaced = previous.get(model) if model_proven and not rewritten else None
    if replaced is not None and replaced != fingerprint:
        bind.execute(
            sa.text(
                "UPDATE kb_documents SET chunk_metadata = CAST(replace(chunk_metadata::text, :old, :new) AS jsonb) "
                "WHERE kb_id = :kb_id AND strpos(chunk_metadata::text, :old) > 0"
            ),
            {"old": replaced, "new": fingerprint, "kb_id": row.id},
        )
        bind.execute(
            sa.text(
                "UPDATE kb_source_files SET processing_fingerprint = :new "
                "WHERE kb_id = :kb_id AND processing_fingerprint = :old"
            ),
            {"old": replaced, "new": fingerprint, "kb_id": row.id},
        )
        settings = json.loads(json.dumps(settings).replace(replaced, fingerprint))
        chunk_fingerprints = _chunk_fingerprints(bind, row.id)

    if not model_proven or rewritten or (chunk_fingerprints and chunk_fingerprints != {fingerprint}):
        _mark_for_reindex(settings)
    bind.execute(
        sa.text("UPDATE knowledge_bases SET config = CAST(:config AS jsonb) WHERE id = :kb_id"),
        {"config": json.dumps({**settings, "cache_fingerprint": fingerprint}), "kb_id": row.id},
    )


def upgrade() -> None:
    bind = op.get_bind()
    candidate_models, default_model = _tenant_embedding_models(bind)
    rows = bind.execute(sa.text("SELECT id, config, extra_metadata FROM knowledge_bases ORDER BY id")).all()
    for row in rows:
        _rewrite_knowledge_base(bind, row, candidate_models, default_model)


def downgrade() -> None:
    op.execute(
        'UPDATE knowledge_bases SET config = config || \'{"vector_db_type": "pgvector"}\'::jsonb '
        "WHERE NOT config ? 'vector_db_type'"
    )
