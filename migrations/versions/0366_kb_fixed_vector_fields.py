"""Give ``kb_documents`` fixed ``title``, ``description`` and ``context`` vector columns and retire the other fields.

A knowledge base may index three fields beside the chunk body: ``title``, ``description`` and ``context``. Each
has a ``vector(1536)`` column on ``kb_documents`` with an HNSW cosine index, which this revision owns; the runtime
no longer adds columns. The upgrade:

1. Adds the three columns where they are missing and converts an existing column of another vector type.
2. Copies ``section_title_embedding`` into ``title_embedding`` on every row whose ``title_embedding`` is NULL. A KB
   configured with ``section_title`` and not ``title`` stored its title vectors (the document title, falling back to
   the section heading) in ``section_title_embedding``; the vectors are the same text ``title`` embeds, so copying
   them keeps those KBs' title scores without re-embedding any chunk.
3. Rewrites each stored KB config: ``section_title`` becomes ``title`` (kept once) and every other name outside
   the three fields, ``summary`` included, is removed from ``multi_vector_fields`` and from the keys of
   ``default_field_alphas``. A ``section_title`` weight becomes the ``title`` weight unless a ``title`` weight is
   already stored. Nothing ever wrote a chunk's ``summary`` metadata, so a ``summary`` vector was always empty.
4. Recomputes the cache fingerprint of each rewritten KB, which hashes its vector fields and weights, so the
   rewrite does not make the KB look stale and trigger a paid rebuild. The old fingerprint is reproduced from the
   stored settings for each embedding model the KB can have used; a stored fingerprint is replaced only when it
   equals that reproduction, in the KB config, its chunks' metadata and its ``kb_source_files`` rows. A stored
   fingerprint that matches no reproduction was already stale and is left as it is.
5. Drops every other vector column on ``kb_documents`` (``section_title_embedding``, ``summary_embedding`` and
   any column a KB added for another field name) with its index.
6. Builds the three HNSW indexes ``CONCURRENTLY`` outside the transaction, after dropping an invalid index of the
   same name left by an interrupted build.

The dropped columns and the removed config names are irreversible: the downgrade keeps the fixed columns and their
indexes and cannot restore the dropped vectors or the original configs.

``backward_compatible = True``: the previous release adds the configured field columns itself, writes the three
fields by name, and reads ``title`` from ``title_embedding``; none of the rewritten configs names a field it would
look for elsewhere.

Revision ID: 0366_kb_fixed_vector_fields
Revises: 0365_kb_documents_fixed_schema
Create Date: 2026-11-22
"""

from __future__ import annotations

import json
from typing import Any

from alembic import op
import sqlalchemy as sa

revision = "0366_kb_fixed_vector_fields"
down_revision = "0365_kb_documents_fixed_schema"
branch_labels = None
depends_on = None
backward_compatible = True

_FIELDS = ("title", "description", "context")
_VECTOR_TYPE = "vector(1536)"
_DEFAULT_EMBEDDING_MODEL = "openai/text-embedding-3-small"


def _vector_columns(bind: sa.engine.Connection) -> dict[str, str]:
    rows = bind.execute(
        sa.text(
            "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
            "JOIN pg_type t ON t.oid = a.atttypid "
            "WHERE a.attrelid = 'public.kb_documents'::regclass AND a.attnum > 0 AND NOT a.attisdropped "
            "AND t.typname = 'vector'"
        )
    ).all()
    return {row[0]: row[1] for row in rows}


def _rewritten_fields(fields: list[str]) -> list[str]:
    rewritten: list[str] = []
    for field in fields:
        name = "title" if field == "section_title" else field
        if name in _FIELDS and name not in rewritten:
            rewritten.append(name)
    return rewritten


def _rewritten_alphas(alphas: dict[str, Any]) -> dict[str, Any]:
    rewritten = {name: value for name, value in alphas.items() if name in _FIELDS}
    if "section_title" in alphas and "title" not in alphas:
        rewritten["title"] = alphas["section_title"]
    return rewritten


def _stored_effective_settings(
    fields: list[str], alphas: dict[str, Any] | None, *, contextual: bool
) -> tuple[list[str], dict[str, float]]:
    """The vector fields and weights a KB loaded from these stored settings before this revision.

    Mirrors the earlier ``KBConfig`` defaults (0.05 for ``summary`` and ``description``) and ``KnowledgeBase``
    normalisation (``context`` appended for a contextual model; weights kept for configured fields only).
    """
    effective_fields = list(fields)
    if alphas is None:
        effective_alphas = {name: 0.05 for name in ("summary", "description") if name in effective_fields}
    else:
        effective_alphas = {
            str(name): float(value)
            for name, value in alphas.items()
            if name in effective_fields and isinstance(value, int | float)
        }
    if contextual and "context" not in effective_fields:
        effective_fields.append("context")
    return effective_fields, {name: value for name, value in effective_alphas.items() if name in effective_fields}


def _knowledge_base(row: Any, config: dict[str, Any]) -> Any:
    """Construct the KB the loader would build from this row and config, without its owner scope."""
    from framework.knowledge.knowledge_base import KnowledgeBase

    kb = KnowledgeBase(
        name=row.name,
        description=row.description or "",
        source_paths=config.get("source_paths") or [],
        source_type=config["source_type"],
        is_public=row.is_public,
        created_by_user_id=row.created_by_user_id,
        tenant=config.get("tenant"),
        tags=config["tags"],
        group=config["group"],
        icon=config["icon"],
        icon_variant=config["icon_variant"],
        icon_color=config["icon_color"],
        animation_type=config["animation_type"],
        chunk_size=config["chunk_size"],
        overlap_percentage=config["overlap_percentage"],
        chunking_strategy=config.get("chunking_strategy"),
        embedding_model=config.get("embedding_model"),
        vector_db_type=config["vector_db_type"],
        kb_metadata=row.extra_metadata or {},
        chunk_context_model=config.get("contextual_model"),
        enrichment_schema=config.get("enrichment_schema"),
        reranker_model=config.get("reranker_model"),
        multi_vector_fields=config.get("multi_vector_fields"),
        contextual_batch_size=config["contextual_batch_size"],
        context_max_chars=config["context_max_chars"],
        default_title_alpha=config.get("default_title_alpha"),
        default_field_alphas=config.get("default_field_alphas"),
        reranker_top_n=config["reranker_top_n"],
        query_processor_config=config.get("query_processor_config"),
        source_config=config.get("source_config") or {},
    )
    kb._id = str(row.id)
    return kb


def _fingerprint_replacements(
    row: Any,
    stored_config: dict[str, Any],
    rewritten_config: dict[str, Any],
    stored_fingerprints: set[str],
    candidate_models: list[str],
) -> dict[str, str]:
    """Map each stored fingerprint reproduced from the stored settings to its value under the rewritten ones."""
    from framework.knowledge.kb_persistence import kb_cache_fingerprint_of, kb_cache_fingerprint_payload

    kb = _knowledge_base(row, rewritten_config)
    stored_fields, stored_alphas = _stored_effective_settings(
        stored_config.get("multi_vector_fields") or [],
        stored_config.get("default_field_alphas"),
        contextual=bool(stored_config.get("contextual_model")),
    )
    replacements: dict[str, str] = {}
    for model in candidate_models:
        kb._prepared_embedding_model = model
        payload = kb_cache_fingerprint_payload(kb)
        stored = kb_cache_fingerprint_of(
            {**payload, "multi_vector_fields": stored_fields, "default_field_alphas": stored_alphas}
        )
        if stored in stored_fingerprints:
            replacements[stored] = kb_cache_fingerprint_of(payload)
    return replacements


def _candidate_embedding_models(bind: sa.engine.Connection, config: dict[str, Any]) -> list[str]:
    models = [config["embedding_model"]] if config.get("embedding_model") else []
    enabled = bind.execute(
        sa.text("SELECT llm_enabled_embedding_models FROM tenant_config ORDER BY id LIMIT 1")
    ).scalar_one_or_none()
    models.extend(enabled or [])
    models.append(_DEFAULT_EMBEDDING_MODEL)
    return list(dict.fromkeys(models))


def _rewrite_knowledge_bases(bind: sa.engine.Connection) -> None:
    rows = bind.execute(
        sa.text(
            "SELECT id, name, description, is_public, created_by_user_id, extra_metadata, config "
            "FROM knowledge_bases "
            "WHERE jsonb_typeof(config->'multi_vector_fields') = 'array' "
            "OR jsonb_typeof(config->'default_field_alphas') = 'object' "
            "ORDER BY id"
        )
    ).all()
    for row in rows:
        config = row.config
        fields = config.get("multi_vector_fields") or []
        alphas = config.get("default_field_alphas")
        rewritten_fields = _rewritten_fields(fields)
        rewritten_alphas = None if alphas is None else _rewritten_alphas(alphas)
        if rewritten_fields == fields and rewritten_alphas == alphas:
            continue
        rewritten_config = {**config, "multi_vector_fields": rewritten_fields}
        if alphas is not None:
            rewritten_config["default_field_alphas"] = rewritten_alphas

        stored_fingerprints = {
            value
            for (value,) in bind.execute(
                sa.text(
                    "SELECT DISTINCT chunk_metadata->>'kb_cache_fingerprint' FROM kb_documents "
                    "WHERE kb_id = :kb_id AND chunk_metadata ? 'kb_cache_fingerprint' "
                    "UNION SELECT processing_fingerprint FROM kb_source_files WHERE kb_id = :kb_id"
                ),
                {"kb_id": row.id},
            )
        }
        if config.get("cache_fingerprint"):
            stored_fingerprints.add(config["cache_fingerprint"])
        replacements = _fingerprint_replacements(
            row, config, rewritten_config, stored_fingerprints, _candidate_embedding_models(bind, config)
        )

        config_text = json.dumps(rewritten_config)
        for old, new in replacements.items():
            config_text = config_text.replace(old, new)
        bind.execute(
            sa.text("UPDATE knowledge_bases SET config = CAST(:config AS jsonb) WHERE id = :kb_id"),
            {"config": config_text, "kb_id": row.id},
        )
        for old, new in replacements.items():
            bind.execute(
                sa.text(
                    "UPDATE kb_documents SET chunk_metadata = CAST(replace(chunk_metadata::text, :old, :new) AS jsonb) "
                    "WHERE kb_id = :kb_id AND strpos(chunk_metadata::text, :old) > 0"
                ),
                {"old": old, "new": new, "kb_id": row.id},
            )
            bind.execute(
                sa.text(
                    "UPDATE kb_source_files SET processing_fingerprint = :new "
                    "WHERE kb_id = :kb_id AND processing_fingerprint = :old"
                ),
                {"old": old, "new": new, "kb_id": row.id},
            )


def upgrade() -> None:
    bind = op.get_bind()
    columns = _vector_columns(bind)
    for field in _FIELDS:
        column = f"{field}_embedding"
        if column not in columns:
            op.execute(f"ALTER TABLE kb_documents ADD COLUMN {column} {_VECTOR_TYPE}")
        elif columns[column] != _VECTOR_TYPE:
            op.execute(
                f"ALTER TABLE kb_documents ALTER COLUMN {column} TYPE {_VECTOR_TYPE} USING {column}::{_VECTOR_TYPE}"
            )

    if "section_title_embedding" in columns:
        op.execute(
            "UPDATE kb_documents SET title_embedding = section_title_embedding "
            "WHERE title_embedding IS NULL AND section_title_embedding IS NOT NULL"
        )

    _rewrite_knowledge_bases(bind)

    for column in sorted(set(columns) - {"embedding", *(f"{field}_embedding" for field in _FIELDS)}):
        op.execute(f'ALTER TABLE kb_documents DROP COLUMN "{column}"')

    with op.get_context().autocommit_block():
        for field in _FIELDS:
            index = f"idx_kb_documents_{field}_hnsw"
            invalid = bind.execute(
                sa.text(
                    "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                    "WHERE c.relname = :index AND NOT i.indisvalid"
                ),
                {"index": index},
            ).first()
            if invalid is not None:
                op.execute(f"DROP INDEX CONCURRENTLY {index}")
            op.execute(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index} ON kb_documents "
                f"USING hnsw ({field}_embedding vector_cosine_ops) WITH (m = 24, ef_construction = 200)"
            )


def downgrade() -> None:
    pass
