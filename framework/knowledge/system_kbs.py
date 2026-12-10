"""
System knowledge base registry.

``system_kb()`` registration calls populate the framework-wide ``SYSTEM_KB_SPECS``
at import time. Prefer ``knowledge_bases/<name>/KB.yaml`` for code-managed seeds:
``load_tenant_system_kb_specs(tenant)`` returns the framework specs plus the specs
built from the templates that apply to that tenant, as a value that never touches
the framework registry. ``sync_system_kb_catalog(db, specs)`` upserts those specs
into ``knowledge_bases`` and creates missing default ``agent_knowledge_bases`` rows
— called by ``bootstrap_tenant`` on startup and first tenant access.
Source indexing is intentionally separate: call ``reindex_system_kb_sources()``
from an explicit operational job when crawling, embedding, or vector writes are allowed.

Usage:
    from framework.knowledge.system_kbs import system_kb

    system_kb(
        id="a1b2c3d4-...",
        name="Operations Handbook",
        description="Internal operations guidance",
        agents=["MainAgent"],
        tags=["operations", "handbook"],
        icon="database",
        icon_color="green",
    )
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json as _json
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from config.settings import DEFAULT_EMBEDDING_MODEL
from framework.content_layout import validate_agent_names
from framework.database.bounded_transaction import lock_wait
from framework.knowledge.constants import DEFAULT_CHUNK_SIZE
from framework.knowledge.exceptions import KnowledgeBaseError
from framework.knowledge.kb_config import KnowledgeBaseSettings
from framework.knowledge.kb_persistence import kb_cache_fingerprint
from framework.knowledge.kb_templates import load_system_kb_template_kwargs
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.processing_status import get_processing_status, with_processing_status, write_processing_status
from framework.llm.litellm_errors import litellm_exception_types
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import exception_log_data
from framework.services.agent_tool_requirements import sync_agent_tool_requirements
from framework.services.tenant_llm_service import resolve_tenant_model

logger = get_logger()

_SYSTEM_KB_METADATA = {"managed_by": "system_kb"}
# Resolved once at import so catalog sync does no path I/O on the event loop.
_PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Settings a system KB uses where they differ from the ``KnowledgeBaseSettings`` defaults.
_DEFAULT_CONFIG: dict[str, Any] = {"chunk_size": DEFAULT_CHUNK_SIZE}


@dataclass(frozen=True)
class SystemKBSpec:
    """Spec for a system knowledge base, mirroring the DB schema."""

    id: str
    name: str
    description: str
    agents: tuple[str, ...]
    is_public: bool = True
    source_path: str | None = None
    config: dict[str, Any] = field(default_factory=dict)


SYSTEM_KB_SPECS: dict[str, SystemKBSpec] = {}


def _best_effort_reindex_exception_types() -> tuple[type[BaseException], ...]:
    """Errors that should be reported per-KB during explicit reindex jobs."""
    return (KnowledgeBaseError, RuntimeError, OSError, ValueError, *litellm_exception_types())


def system_kb(
    *,
    id: str,
    name: str,
    description: str,
    agents: list[str] | None,
    is_public: bool = True,
    source_path: str | None = None,
    tags: list[str] | None = None,
    icon: str = "database",
    icon_color: str = "blue",
    **config_overrides: Any,
) -> None:
    """Register a framework-wide system knowledge base spec.

    Args:
        id: Stable UUID for this KB.
        name: Human-readable KB name (unique).
        description: What this KB contains.
        agents: Agent names that receive this KB as an initial assignment default.
            Existing tenant assignment choices are preserved.
        is_public: Whether unauthenticated access is allowed.
        source_path: Path to source file (relative to project root) for
            explicit reindexing. Deploy/catalog sync records this source but
            never indexes it.
        tags: Categorization tags (merged into config).
        icon: Icon identifier for UI display.
        icon_color: Icon color for UI display.
        **config_overrides: Any other ``KnowledgeBaseSettings`` field except ``embedding_model``, which
            catalog sync resolves for the tenant.
    """
    _add_spec(
        SYSTEM_KB_SPECS,
        _build_spec(
            id=id,
            name=name,
            description=description,
            agents=agents,
            is_public=is_public,
            source_path=source_path,
            tags=tags,
            icon=icon,
            icon_color=icon_color,
            **config_overrides,
        ),
    )


def _build_spec(
    *,
    id: str,
    name: str,
    description: str,
    agents: list[str] | None,
    is_public: bool = True,
    source_path: str | None = None,
    tags: list[str] | None = None,
    icon: str = "database",
    icon_color: str = "blue",
    **config_overrides: Any,
) -> SystemKBSpec:
    return SystemKBSpec(
        id=id,
        name=name,
        description=description,
        agents=tuple(validate_agent_names(agents)),
        is_public=is_public,
        source_path=source_path,
        config={
            **_DEFAULT_CONFIG,
            "tags": _validate_system_kb_tags(tags),
            "icon": icon,
            "icon_color": icon_color,
            **config_overrides,
        },
    )


def _add_spec(specs_by_name: dict[str, SystemKBSpec], candidate: SystemKBSpec) -> None:
    """Add ``candidate``; names and ids are unique, and re-adding an identical spec is a no-op."""
    existing = specs_by_name.get(candidate.name)
    if existing is not None:
        if existing == candidate:
            return
        raise ValueError(
            f"Duplicate system_kb registration for name {candidate.name!r}. "
            "Knowledge base names are unique; rename the KB or remove the conflicting registration."
        )

    duplicate_id = next((spec.name for spec in specs_by_name.values() if spec.id == candidate.id), None)
    if duplicate_id is not None:
        raise ValueError(
            f"Duplicate system_kb id {candidate.id!r} for {candidate.name!r}; already used by {duplicate_id!r}."
        )

    specs_by_name[candidate.name] = candidate


async def load_tenant_system_kb_specs(tenant_name: str) -> list[SystemKBSpec]:
    """Return the framework specs plus the specs of the KB templates that apply to ``tenant_name``.

    Template bindings resolve against the current tenant's ``tenant_config``. Name and id uniqueness is
    validated over the combined list; the framework registry is not modified.
    """
    specs_by_name = dict(SYSTEM_KB_SPECS)
    for template_kwargs in await load_system_kb_template_kwargs(tenant_name):
        _add_spec(specs_by_name, _build_spec(**template_kwargs))
    return list(specs_by_name.values())


def _validate_system_kb_tags(tags: list[str] | None) -> list[str]:
    if tags is None:
        return []
    if not isinstance(tags, list):
        raise TypeError("system_kb tags must be a list of strings")
    validated: list[str] = []
    seen: set[str] = set()
    for index, tag in enumerate(tags):
        if not isinstance(tag, str):
            raise TypeError(f"system_kb tags[{index}] must be a string")
        if not tag:
            raise ValueError(f"system_kb tags[{index}] cannot be blank")
        if tag != tag.strip():
            raise ValueError(f"system_kb tags[{index}] cannot contain leading or trailing whitespace")
        if tag in seen:
            raise ValueError(f"system_kb tags contains duplicate value {tag!r}")
        seen.add(tag)
        validated.append(tag)
    return validated


# ---------------------------------------------------------------------------
# DB sync
# ---------------------------------------------------------------------------

_SYSTEM_KB_CATALOG_LOCK_KEY = "agentflow:system-kb-catalog-sync:v1"
_SYSTEM_KB_CATALOG_LOCK_TIMEOUT_SECONDS = 5.0


class SystemKBCatalogBusy(RuntimeError):
    """Raised when catalog convergence cannot safely run yet."""


async def _system_kb_rows(session: Any, specs: list[SystemKBSpec]) -> dict[str, tuple[str, dict[str, Any]]]:
    """The stored embedding model and ``extra_metadata`` of each spec's existing row, in one query."""
    rows = await session.execute(
        text(
            "SELECT id::text AS id, config->>'embedding_model' AS embedding_model, extra_metadata "
            "FROM knowledge_bases WHERE id = ANY(CAST(:ids AS uuid[]))"
        ),
        {"ids": [spec.id for spec in specs]},
    )
    return {row.id: (row.embedding_model, row.extra_metadata or {}) for row in rows.all()}


def _system_kb_config(spec: SystemKBSpec, *, embedding_model: str, extra_metadata: dict[str, Any]) -> dict[str, Any]:
    """The exact row config a spec converges to: its settings, the KB's embedding model and their fingerprint."""
    spec_settings = dict(spec.config)
    # Persist source_paths in the row config for website seeds so load_from_database() rehydrates the URL.
    if spec.source_path and spec_settings.get("source_type") == "website":
        spec_settings["source_paths"] = [spec.source_path]
    settings = KnowledgeBaseSettings.model_validate({**spec_settings, "embedding_model": embedding_model})
    config = settings.config_dump()
    config["source_config"] = with_processing_status(
        config["source_config"], get_processing_status(config["source_config"])
    )
    config["cache_fingerprint"] = kb_cache_fingerprint(settings, extra_metadata)
    return config


async def _acquire_catalog_lock(session: Any) -> bool:
    """Take the tenant's catalog advisory lock within the bounded wait; False when another converger holds it."""
    try:
        async with lock_wait(session, _SYSTEM_KB_CATALOG_LOCK_TIMEOUT_SECONDS):
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                {"lock_key": _SYSTEM_KB_CATALOG_LOCK_KEY},
            )
    except DBAPIError as error:
        await session.rollback()
        if getattr(error.orig, "sqlstate", None) != "55P03":
            raise
        logger.warning(
            "System KB catalog sync skipped because another converger held the tenant lock for "
            f"{_SYSTEM_KB_CATALOG_LOCK_TIMEOUT_SECONDS:.1f}s",
            event="kb.system.catalog_sync_lock_skipped",
        )
        return False
    return True


async def _assign_system_kb_agents(session: Any, spec: SystemKBSpec, agent_id_cache: dict[str, str | None]) -> int:
    """Create missing default assignments of a system KB to its active system agents; existing rows are kept."""
    assignments_created = 0
    for agent_name in spec.agents:
        if agent_name not in agent_id_cache:
            agent_id_cache[agent_name] = await session.scalar(
                text(
                    "SELECT id FROM agents "
                    "WHERE name = :name AND is_system_agent = true AND archived_at IS NULL LIMIT 1"
                ),
                {"name": agent_name},
            )

        agent_id = agent_id_cache[agent_name]
        if not agent_id:
            logger.warning(
                f"Agent '{agent_name}' not found, skipping KB assignment for '{spec.name}'",
                event="kb.system.agent_missing",
            )
            continue

        result = await session.execute(
            text("""
                INSERT INTO agent_knowledge_bases
                    (agent_id, knowledge_base_id, created_at, updated_at)
                VALUES (:agent_id, CAST(:kb_id AS uuid), NOW(), NOW())
                ON CONFLICT (agent_id, knowledge_base_id)
                    DO NOTHING
            """),
            {"agent_id": agent_id, "kb_id": spec.id},
        )
        assignments_created += result.rowcount or 0
    return assignments_created


async def _deactivate_stale_system_kbs(session: Any, active_spec_ids: list[str]) -> tuple[int, int]:
    """Archive system-agent assignments and retire (archive) system KBs no longer in the spec list; returns both counts.

    Retirement only sets ``archived_at``; publication state is kept, and the catalog sync clears it if the spec returns.
    """
    if active_spec_ids:
        result = await session.execute(
            text("""
                UPDATE agent_knowledge_bases akb
                SET archived_at = NOW(), updated_at = NOW()
                FROM knowledge_bases kb, agents a
                WHERE akb.knowledge_base_id = kb.id
                  AND akb.agent_id = a.id
                  AND akb.archived_at IS NULL
                  AND a.is_system_agent = true
                  AND kb.extra_metadata @> '{"managed_by": "system_kb"}'::jsonb
                  AND NOT (akb.knowledge_base_id = ANY(CAST(:active_spec_ids AS uuid[])))
            """),
            {"active_spec_ids": active_spec_ids},
        )
    else:
        result = await session.execute(
            text("""
                UPDATE agent_knowledge_bases akb
                SET archived_at = NOW(), updated_at = NOW()
                FROM knowledge_bases kb, agents a
                WHERE akb.knowledge_base_id = kb.id
                  AND akb.agent_id = a.id
                  AND akb.archived_at IS NULL
                  AND a.is_system_agent = true
                  AND kb.extra_metadata @> '{"managed_by": "system_kb"}'::jsonb
            """)
        )
    assignments_pruned = result.rowcount or 0

    if active_spec_ids:
        result = await session.execute(
            text("""
                UPDATE knowledge_bases
                SET archived_at = NOW(), updated_at = NOW()
                WHERE archived_at IS NULL
                  AND extra_metadata @> '{"managed_by": "system_kb"}'::jsonb
                  AND NOT (id = ANY(CAST(:active_spec_ids AS uuid[])))
            """),
            {"active_spec_ids": active_spec_ids},
        )
    else:
        result = await session.execute(
            text("""
                UPDATE knowledge_bases
                SET archived_at = NOW(), updated_at = NOW()
                WHERE archived_at IS NULL
                  AND extra_metadata @> '{"managed_by": "system_kb"}'::jsonb
            """)
        )
    kbs_deactivated = result.rowcount or 0
    return assignments_pruned, kbs_deactivated


async def sync_system_kb_catalog(db: Any, specs: list[SystemKBSpec], *, tenant: str) -> dict[str, int]:
    """Sync system KB specs into ``knowledge_bases`` and ``agent_knowledge_bases``.

    Catalog metadata converges to code specs. ``agents`` supplies initial
    assignment defaults only: existing active or inactive rows are tenant-owned
    and are never overwritten or pruned while the KB remains in the catalog.

    ``specs`` is the tenant's complete spec list (``load_tenant_system_kb_specs``);
    a system KB missing from it is deactivated. This catalog operation is deploy-safe:
    it performs database metadata/assignment writes only and never constructs a
    KnowledgeBase, crawler, embedder, or vector index.

    A KB keeps the embedding model its row stores. A new KB stores the embedding model the ``tenant`` model
    waterfall resolves for the platform default, so every system KB row names the model its chunks use.

    ``skipped_locked`` is one when another converger held the transaction lock
    for the bounded acquisition window. Callers must treat that result as
    incomplete rather than caching bootstrap success.
    """
    kbs_upserted = 0
    assignments_created = 0
    agent_id_cache: dict[str, str | None] = {}
    name_collisions: list[str] = []

    skipped = {
        "kbs_upserted": 0,
        "kbs_deactivated": 0,
        "kb_assignments_created": 0,
        "kb_assignments_pruned": 0,
        "skipped_locked": 1,
    }
    # The model waterfall takes its own session, so a new KB's default model is resolved before the catalog lock.
    async with db.async_session_factory() as session:
        existing_rows = await _system_kb_rows(session, specs)
    default_embedding_model: str | None = None
    if any(existing_rows.get(spec.id, (None, {}))[0] is None for spec in specs):
        default_embedding_model = (
            await resolve_tenant_model(tenant, DEFAULT_EMBEDDING_MODEL, allow_fallback=True)
        ).model

    async with db.async_session_factory() as session:
        if not await _acquire_catalog_lock(session):
            return skipped
        existing_rows = await _system_kb_rows(session, specs)
        for spec in specs:
            collision = await session.execute(
                text("""
                    SELECT id::text
                    FROM knowledge_bases
                    WHERE name = :name AND id::text <> :id
                    LIMIT 1
                """),
                {"name": spec.name, "id": spec.id},
            )
            collision_row = collision.fetchone()
            if collision_row is not None:
                name_collisions.append(f"{spec.name} existing_id={collision_row[0]} desired_id={spec.id}")
                logger.error(
                    f"System KB '{spec.name}' collides with an existing tenant KB id={collision_row[0]}; "
                    "skipping this managed KB",
                    event="kb.system.tenant_kb_collision",
                )
                continue

            stored_model, stored_metadata = existing_rows.get(spec.id, (None, {}))
            embedding_model = stored_model or default_embedding_model
            if embedding_model is None:
                # A row lost its model between the unlocked read and the lock; the next converger resolves it.
                await session.rollback()
                return skipped
            upsert_config = _system_kb_config(
                spec,
                embedding_model=embedding_model,
                extra_metadata={**stored_metadata, **_SYSTEM_KB_METADATA},
            )
            params = {
                "id": spec.id,
                "name": spec.name,
                "description": spec.description,
                "is_public": spec.is_public,
                "config": _json.dumps(upsert_config),
                "metadata": _json.dumps(_SYSTEM_KB_METADATA),
            }

            result = await session.execute(
                text("""
                    INSERT INTO knowledge_bases
                        (id, name, description, is_public, config, published_at,
                         extra_metadata, created_at, updated_at)
                    VALUES
                        (CAST(:id AS uuid), :name, :description,
                         :is_public, CAST(:config AS jsonb), NOW(),
                         CAST(:metadata AS jsonb), NOW(), NOW())
                    ON CONFLICT (id) DO UPDATE SET
                        name = EXCLUDED.name, description = EXCLUDED.description,
                        is_public = EXCLUDED.is_public,
                        config = jsonb_set(EXCLUDED.config, '{source_config,processing_status}',
                            COALESCE(knowledge_bases.config#>'{source_config,processing_status}', 'null'::jsonb)),
                        published_at = CASE WHEN NOT knowledge_bases.source_index_empty
                            THEN COALESCE(knowledge_bases.published_at, NOW()) END,
                        archived_at = NULL,
                        extra_metadata = COALESCE(knowledge_bases.extra_metadata, '{}'::jsonb)
                            || EXCLUDED.extra_metadata,
                        updated_at = NOW()
                """),
                params,
            )
            if result.rowcount:
                kbs_upserted += 1

            assignments_created += await _assign_system_kb_agents(session, spec, agent_id_cache)

        assignments_pruned, kbs_deactivated = await _deactivate_stale_system_kbs(session, [spec.id for spec in specs])

        await sync_agent_tool_requirements(db, session=session)
        await session.commit()

    if name_collisions:
        raise ValueError("System KB name collision(s): " + "; ".join(name_collisions))

    spec_count = len(specs)
    if kbs_upserted or kbs_deactivated:
        logger.info(
            f"System KBs synced: {kbs_upserted}/{spec_count} upserted, "
            f"{kbs_deactivated} stale KBs deactivated, {assignments_created} assignments, "
            f"{assignments_pruned} pruned"
        )
    else:
        logger.info(f"System KBs: {spec_count} verified")

    return {
        "kbs_upserted": kbs_upserted,
        "kbs_deactivated": kbs_deactivated,
        "kb_assignments_created": assignments_created,
        "kb_assignments_pruned": assignments_pruned,
        "skipped_locked": 0,
    }


async def reindex_system_kb_sources(
    db: Any,
    specs: list[SystemKBSpec],
    *,
    tenant: str,
    force_rebuild: bool = False,
) -> dict[str, int]:
    """Index source-backed system KBs.

    This is the explicit effectful operation for source reads, website crawling,
    cache-fingerprint rebuilds, embeddings, and vector writes. Deploy migration
    and bootstrap paths must use ``sync_system_kb_catalog`` instead.
    """
    catalog_stats = await sync_system_kb_catalog(db, specs=specs, tenant=tenant)
    if catalog_stats.get("skipped_locked"):
        raise SystemKBCatalogBusy("System KB catalog sync is already running; retry reindexing after it completes")

    specs_with_sources = [s for s in specs if s.source_path]
    stats = {
        "source_kbs_total": len(specs_with_sources),
        "source_kbs_indexed": 0,
        "source_kbs_skipped": 0,
        "source_kbs_missing": 0,
        "source_kbs_failed": 0,
    }

    if specs_with_sources:
        project_root = _PROJECT_ROOT

        # Single query: get doc counts for all system KB IDs at once
        spec_ids = [s.id for s in specs_with_sources]
        async with db.async_session_factory() as session:
            result = await session.execute(
                text(
                    "SELECT CAST(kb_id AS text), COUNT(*)"
                    " FROM kb_documents"
                    " WHERE kb_id = ANY(CAST(:ids AS uuid[]))"
                    " GROUP BY kb_id"
                ),
                {"ids": spec_ids},
            )
            doc_counts = {row[0]: row[1] for row in result.all()}

        for spec in specs_with_sources:
            if not spec.source_path:
                continue

            processing_started = False
            try:
                kb = await KnowledgeBase.load_from_database(spec.id, include_unavailable=True, include_empty=True)
                if not kb:
                    stats["source_kbs_missing"] += 1
                    logger.warning(
                        f"System KB '{spec.name}' is missing from the catalog; run catalog sync first",
                        event="kb.system.catalog_missing",
                    )
                    continue
                await kb.adopt_tenant_embedding_model()
                if doc_counts.get(spec.id, 0) > 0:
                    await kb.initialize()
                    if not force_rebuild and await kb._is_cache_valid():
                        stats["source_kbs_skipped"] += 1
                        continue
                async with db.async_session_factory() as session:
                    await write_processing_status(session, spec.id, "processing")
                    await session.commit()
                processing_started = True
                if spec.config.get("source_type") == "website":
                    # source_paths/source_config were rehydrated by
                    # load_from_database() from the upserted row config above.
                    if not kb._initialized:
                        await kb.initialize()
                    indexed_document_ids = await kb.build_or_load(force_rebuild=force_rebuild)
                    chunk_count = kb._last_build_chunk_count
                    if indexed_document_ids and chunk_count:
                        async with db.async_session_factory() as session:
                            await write_processing_status(session, spec.id, "ready")
                            await session.commit()
                        stats["source_kbs_indexed"] += 1
                        logger.info(
                            f"Reindexed website '{spec.source_path}' into '{spec.name}' "
                            f"({len(indexed_document_ids)} documents, {chunk_count} chunks)"
                        )
                    else:
                        async with db.async_session_factory() as session:
                            await write_processing_status(session, spec.id, "failed")
                            await session.commit()
                        stats["source_kbs_failed"] += 1
                        logger.warning(
                            f"Reindexing website '{spec.source_path}' for '{spec.name}' produced no searchable index; "
                            "the previously published index was preserved",
                            event="kb.system.website_reindex_empty",
                        )
                    continue

                source_file = project_root / spec.source_path
                if not source_file.exists():
                    async with db.async_session_factory() as session:
                        await write_processing_status(session, spec.id, "failed")
                        await session.commit()
                    stats["source_kbs_missing"] += 1
                    logger.warning(f"System KB source not found: {source_file}", event="kb.system.source_missing")
                    continue

                if not kb._initialized:
                    await kb.initialize()
                await kb.replace_files([str(source_file)])
                chunk_count = kb._last_build_chunk_count
                if chunk_count:
                    async with db.async_session_factory() as session:
                        await write_processing_status(session, spec.id, "ready")
                        await session.commit()
                    stats["source_kbs_indexed"] += 1
                    logger.info(f"Reindexed '{spec.source_path}' into '{spec.name}' ({chunk_count} chunks)")
                else:
                    async with db.async_session_factory() as session:
                        await write_processing_status(session, spec.id, "failed")
                        await session.commit()
                    stats["source_kbs_failed"] += 1
                    logger.warning(
                        f"Reindexing '{spec.source_path}' for '{spec.name}' produced no chunks",
                        event="kb.system.reindex_empty",
                    )
            except _best_effort_reindex_exception_types() as e:
                if processing_started:
                    async with db.async_session_factory() as session:
                        await write_processing_status(session, spec.id, "failed")
                        await session.commit()
                stats["source_kbs_failed"] += 1
                logger.warning(
                    "Failed to reindex system KB source",
                    event="kb.system.reindex_failed",
                    data={"source_path": str(spec.source_path), "kb_name": spec.name, **exception_log_data(e)},
                )

        if stats["source_kbs_indexed"]:
            logger.info(f"System KB reindexing: {stats['source_kbs_indexed']} source KBs indexed")

    return stats
