"""
Knowledge Base persistence utilities.

This module contains helper functions for KB persistence operations.
The main save/load methods are on KnowledgeBase class directly.
"""

from collections.abc import Callable, Mapping
import copy
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from typing import TYPE_CHECKING, Any, Final, cast

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_async_session
from framework.database.migration_models import KnowledgeBaseModel
from framework.knowledge.chunking import (
    ChunkingOverrides,
    ChunkingStrategy,
    chonkie_token_chunking_fingerprint,
    resolve_chunking_config,
    semantic_chunking_fingerprint,
)
from framework.knowledge.kb_config import CACHE_FINGERPRINT_KEY, KnowledgeBaseSettings
from framework.knowledge.processing_status import get_processing_status, with_processing_status
from framework.knowledge.scope_policy import owner_scope_from_columns, validate_knowledge_base_owner_in_session
from framework.llm.embedding_dimensions import EMBEDDING_STORAGE_DIMENSION
from framework.logging.enhanced_logger import get_logger

if TYPE_CHECKING:
    from framework.knowledge.knowledge_base import KnowledgeBase

logger = get_logger()

ConfigPath = tuple[str, ...]


class _RemovedConfigKey:
    def __repr__(self) -> str:
        return "REMOVED_CONFIG_KEY"


REMOVED_CONFIG_KEY: Final = _RemovedConfigKey()
"""A config change value that deletes the key at its path."""

ConfigChanges = Mapping[ConfigPath, object]


class KnowledgeBaseChanged(Exception):
    """The knowledge-base row was written after its writer read it at ``expected_updated_at``."""


@dataclass(frozen=True)
class KnowledgeBaseRowWrite:
    """The committed row state after a targeted write."""

    config: dict[str, Any]
    updated_at: datetime


def config_changes(
    before: Mapping[str, Any], after: Mapping[str, Any], prefix: ConfigPath = ()
) -> dict[ConfigPath, object]:
    """Return the leaf paths whose values differ between two configs.

    A key that is a dict on both sides is compared key by key; any other value is one leaf. A key missing from
    ``after`` maps to ``REMOVED_CONFIG_KEY``.
    """
    changes: dict[ConfigPath, object] = {}
    for key in before.keys() | after.keys():
        path = (*prefix, key)
        if key not in after:
            changes[path] = REMOVED_CONFIG_KEY
            continue
        old, new = before.get(key, REMOVED_CONFIG_KEY), after[key]
        if isinstance(old, dict) and isinstance(new, dict):
            changes.update(config_changes(old, new, path))
        elif old != new:
            changes[path] = copy.deepcopy(new)
    return changes


def apply_config_changes(config: Mapping[str, Any], changes: ConfigChanges) -> dict[str, Any]:
    """Return a copy of ``config`` with each changed path set, or deleted for ``REMOVED_CONFIG_KEY``.

    Missing parent objects are created; a parent that exists and is not an object is an error.
    """
    result = copy.deepcopy(dict(config))
    for path, value in changes.items():
        if not path:
            raise ValueError("A knowledge-base config change needs a non-empty path")
        parent: dict[str, Any] = result
        for depth, key in enumerate(path[:-1]):
            child = parent.get(key)
            if child is None:
                if value is REMOVED_CONFIG_KEY:
                    break
                child = parent[key] = {}
            elif not isinstance(child, dict):
                raise ValueError(f"Knowledge-base config path '{'.'.join(path[: depth + 1])}' is not an object")
            parent = child
        else:
            if value is REMOVED_CONFIG_KEY:
                parent.pop(path[-1], None)
            else:
                parent[path[-1]] = copy.deepcopy(value)
    return result


async def update_knowledge_base_row(
    kb_id: str,
    changes: Callable[[Mapping[str, Any]], ConfigChanges],
    *,
    expected_updated_at: datetime | None,
    description: str | None = None,
) -> KnowledgeBaseRowWrite | None:
    """Write one writer's config keys onto the current row; ``None`` when the row no longer exists.

    The row is locked, ``changes`` receives its current config and returns the paths this writer owns, and only
    those paths change. Every other key keeps the value another writer committed. ``expected_updated_at`` is the
    exact ``updated_at`` the writer read; a row written since raises ``KnowledgeBaseChanged`` and changes nothing.
    ``description`` replaces the description column when given. A scope-owned row is written only while its owner
    scope accepts writes (``KnowledgeBaseOwnerError`` otherwise).
    """

    async with get_async_session() as session:
        written = await update_knowledge_base_row_in_session(
            session, kb_id, changes, expected_updated_at=expected_updated_at, description=description
        )
        await session.commit()
    return written


async def update_knowledge_base_row_in_session(
    session: AsyncSession,
    kb_id: str,
    changes: Callable[[Mapping[str, Any]], ConfigChanges],
    *,
    expected_updated_at: datetime | None,
    description: str | None = None,
) -> KnowledgeBaseRowWrite | None:

    row = (
        await session.execute(
            sa.select(
                KnowledgeBaseModel.config,
                KnowledgeBaseModel.updated_at,
                KnowledgeBaseModel.owner_provider,
                KnowledgeBaseModel.owner_scope_type,
                KnowledgeBaseModel.owner_scope_id,
            )
            .where(KnowledgeBaseModel.id == kb_id)
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        return None
    current_config = cast(dict[str, Any], row.config)
    current_updated_at = cast(datetime, row.updated_at)
    if expected_updated_at is not None and current_updated_at != expected_updated_at:
        raise KnowledgeBaseChanged(f"Knowledge base '{kb_id}' changed after it was read")
    await validate_knowledge_base_owner_in_session(
        session,
        owner_scope_from_columns(
            cast(str | None, row.owner_provider),
            cast(str | None, row.owner_scope_type),
            cast(str | None, row.owner_scope_id),
        ),
    )
    config_writes = changes(copy.deepcopy(current_config))
    values: dict[str, Any] = {}
    if config_writes:
        values["config"] = apply_config_changes(current_config, config_writes)
    if description is not None:
        values["description"] = description
    if not values:
        return KnowledgeBaseRowWrite(config=current_config, updated_at=current_updated_at)
    updated_at = (
        await session.execute(
            sa.update(KnowledgeBaseModel)
            .where(KnowledgeBaseModel.id == kb_id)
            .values(**values, updated_at=sa.func.now())
            .returning(KnowledgeBaseModel.updated_at)
        )
    ).scalar_one()
    return KnowledgeBaseRowWrite(config=values.get("config", current_config), updated_at=cast(datetime, updated_at))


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
    """The processing fingerprint of a KB's current settings (see ``kb_cache_fingerprint``)."""
    return kb_cache_fingerprint(kb.settings, kb.kb_metadata)


def kb_cache_fingerprint(settings: KnowledgeBaseSettings, kb_metadata: Mapping[str, Any] | None) -> str:
    """Hash the inputs that shape a KB's indexed chunks.

    Two KBs with equal fingerprints produce the same chunks and vectors from the same sources. Search-time settings
    (ranking weights, query processing, reranking, contextual batch size) are not inputs, so changing them never
    invalidates an index. The fingerprint is a pure function of the stored settings and the row's metadata.
    """
    config = settings.config_dump()
    source_type = config["source_type"]
    payload: dict[str, Any] = {
        "source_type": source_type,
        # File membership does not change how an existing document is processed.
        # Source completeness is checked separately against indexed identities.
        "source_paths": config["source_paths"] if source_type in {"website", "url"} else [],
        "chunk_size": config["chunk_size"],
        "overlap_percentage": config["overlap_percentage"],
        "chunking_strategy": config["chunking_strategy"],
        "embedding_model": config["embedding_model"],
        "embedding_dimensions": EMBEDDING_STORAGE_DIMENSION,
        "enrichment_schema": config["enrichment_schema"],
        "contextual_model": config["contextual_model"],
        "context_max_chars": config["context_max_chars"],
        "multi_vector_fields": config["multi_vector_fields"],
        "source_config": _stable_source_config(config["source_config"]),
        "chunk_metadata": source_kb_metadata(dict(kb_metadata or {})),
    }
    # Chonkie implementation identity shapes chunks for semantic and token KBs;
    # key it conditionally so unrelated KBs stay stable across upgrades.
    strategy = resolve_chunking_config(
        source_type,
        ChunkingOverrides(
            chunk_size=settings.chunk_size,
            overlap=settings.overlap_percentage,
            strategy=settings.chunking_strategy,
        ),
    ).strategy
    if strategy is ChunkingStrategy.SEMANTIC:
        payload["semantic_chunking"] = semantic_chunking_fingerprint()
    elif strategy is ChunkingStrategy.TOKEN:
        payload["token_chunking"] = chonkie_token_chunking_fingerprint()
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def build_kb_config_dict(kb: "KnowledgeBase") -> dict[str, Any]:
    """The row config of a KB: its settings and their processing fingerprint.

    ``KnowledgeBase.save_to_database()`` inserts it as a new row's config; the settings PATCH diffs two of these to
    find the keys it changed.
    """
    config = kb.settings.config_dump()
    config["source_config"] = with_processing_status(
        config["source_config"], get_processing_status(config["source_config"])
    )
    config[CACHE_FINGERPRINT_KEY] = build_kb_cache_fingerprint(kb)
    return config


async def update_kb_description(kb_id: str, description: str) -> None:
    """Persist a freshly generated KB description without rewriting the full row.

    The create-from-files path moves description generation off the request
    critical path; the detached task uses this to write the result back when
    the LLM call eventually returns. It updates only the description column.
    """
    from framework.database.connection import (  # noqa: PLC0415  # LAYER-1: tests patch framework.database.connection.get_database at its source; a module-level binding would bypass the patch
        get_database,
    )

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.update(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_id).values(description=description)
        )
        await session.commit()


async def mark_enrichment_completed(kb_id: str, completed_at: Any) -> None:
    """Set ``enrichment_completed_at`` on a single KB row without rewriting siblings.

    Used after ``build_or_load`` ran chunk enrichment. It updates only that
    column, so concurrent writers of other columns and config keys keep theirs.
    """
    from framework.database.connection import (  # noqa: PLC0415  # LAYER-1: tests patch framework.database.connection.get_database at its source; a module-level binding would bypass the patch
        get_database,
    )

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.update(KnowledgeBaseModel)
            .where(KnowledgeBaseModel.id == kb_id)
            .values(enrichment_completed_at=completed_at)
        )
        await session.commit()
