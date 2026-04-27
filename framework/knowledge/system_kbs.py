"""
System knowledge base registry.

``system_kb()`` registration calls populate ``SYSTEM_KB_SPECS`` at import time.
Prefer ``knowledge_bases/<name>/KB.yaml`` for code-managed seeds; the direct
function remains the lower-level API used by the template loader.
``sync_system_kbs(db)`` upserts those specs into ``knowledge_bases`` and
``agent_knowledge_bases`` — called by ``bootstrap_tenant`` on startup and first tenant access.

Usage:
    from framework.knowledge.system_kbs import system_kb

    system_kb(
        id="a1b2c3d4-...",
        name="Customer Success Playbook",
        description="Internal playbook for customer success",
        agents=["MainAgent"],
        tags=["customer-success", "playbook"],
        icon="book-open",
        icon_color="green",
    )
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json as _json
from typing import Any

from framework.knowledge.constants import DEFAULT_CHUNK_SIZE
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_DEFAULT_CONFIG: dict[str, Any] = {
    "source_type": "file",
    "chunk_size": DEFAULT_CHUNK_SIZE,
    "overlap_percentage": 0.15,
    "chunking_strategy": None,
    "vector_db_type": "pgvector",
    "group": "Knowledge Bases",
    "icon_variant": "outline",
    "animation_type": "none",
    "contextual_model": None,
    "contextual_mode": "field",
    "contextual_batch_size": 10,
    "context_max_chars": 320,
    "enrichment_schema": None,
    "reranker_model": None,
    "reranker_top_n": 10,
    "multi_vector_fields": None,
    "default_title_alpha": None,
    "default_field_alphas": None,
    "query_processor_config": None,
    # Source-specific knobs (e.g. {"website": {"max_crawl_depth": 3, ...}}).
    # Empty by default — file-source system KBs don't need anything here.
    "source_config": {},
}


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


def system_kb(
    *,
    id: str,
    name: str,
    description: str,
    agents: list[str],
    is_public: bool = True,
    source_path: str | None = None,
    tags: list[str] | None = None,
    icon: str = "circle-stack",
    icon_color: str = "blue",
    **config_overrides: Any,
) -> None:
    """Register a system knowledge base spec.

    Args:
        id: Stable UUID for this KB.
        name: Human-readable KB name (unique).
        description: What this KB contains.
        agents: Agent names to assign this KB to via ``agent_knowledge_bases``.
        is_public: Whether unauthenticated access is allowed.
        source_path: Path to source file (relative to project root) for
            auto-ingestion on first boot. If set and the KB has zero
            documents after creation, the file is automatically indexed.
        tags: Categorization tags (merged into config).
        icon: Icon identifier for UI display.
        icon_color: Icon color for UI display.
        **config_overrides: Override any key from ``_DEFAULT_CONFIG``.
    """
    merged_config = {
        **_DEFAULT_CONFIG,
        "tags": tags or [],
        "icon": icon,
        "icon_color": icon_color,
        **config_overrides,
    }

    SYSTEM_KB_SPECS[name] = SystemKBSpec(
        id=id,
        name=name,
        description=description,
        agents=tuple(agents),
        is_public=is_public,
        source_path=source_path,
        config=merged_config,
    )


# ---------------------------------------------------------------------------
# System KB definitions
#
# Tenant-specific code-managed KBs live as KB.yaml templates and are loaded by
# framework/bootstrap/seed_kbs.py. Call ``register_seed_kbs(tenant_name)``
# during tenant bootstrap to register any KBs appropriate for that tenant.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# DB sync
# ---------------------------------------------------------------------------


async def sync_system_kbs(db: Any, specs: list[SystemKBSpec] | None = None) -> dict[str, int]:
    """Sync system KB specs into ``knowledge_bases`` and ``agent_knowledge_bases``.

    Idempotent upsert — always converges DB to match code specs.

    ``specs`` defaults to a snapshot of the global ``SYSTEM_KB_SPECS``. Callers
    that share the global registry across concurrent tenants should pass their
    own snapshot (taken under a lock) so slow work here — auto-ingestion reads
    source files and runs embeddings — runs without holding the lock.
    """
    from sqlalchemy import text

    if specs is None:
        specs = list(SYSTEM_KB_SPECS.values())

    kbs_upserted = 0
    assignments_created = 0
    agent_id_cache: dict[str, str | None] = {}

    async with db.async_session_factory() as session:
        for spec in specs:
            upsert_config = dict(spec.config)
            # Persist source_paths in the row config for url/website seeds so
            # load_from_database() rehydrates the URL — system KBs have no
            # tenant and can't fall back to save_to_database() for this.
            if spec.source_path and spec.config.get("source_type") in {"url", "website"}:
                upsert_config["source_paths"] = [spec.source_path]
            params = {
                "id": spec.id,
                "name": spec.name,
                "description": spec.description,
                "is_public": spec.is_public,
                "config": _json.dumps(upsert_config),
            }

            result = await session.execute(
                text("""
                    INSERT INTO knowledge_bases
                        (id, name, description, is_public, config, is_active, created_at, updated_at)
                    VALUES
                        (CAST(:id AS uuid), :name, :description,
                         :is_public, CAST(:config AS jsonb), true, NOW(), NOW())
                    ON CONFLICT (id) DO UPDATE SET
                        name = EXCLUDED.name, description = EXCLUDED.description,
                        is_public = EXCLUDED.is_public, config = EXCLUDED.config,
                        is_active = true, updated_at = NOW()
                """),
                params,
            )
            if result.rowcount:
                kbs_upserted += 1

            for agent_name in spec.agents:
                if agent_name not in agent_id_cache:
                    agent_id_cache[agent_name] = await session.scalar(
                        text(
                            "SELECT id FROM agents "
                            "WHERE name = :name AND implementation_type = 'system' AND is_active = true "
                            "LIMIT 1"
                        ),
                        {"name": agent_name},
                    )

                agent_id = agent_id_cache[agent_name]
                if not agent_id:
                    logger.warning(f"Agent '{agent_name}' not found, skipping KB assignment for '{spec.name}'")
                    continue

                result = await session.execute(
                    text("""
                        INSERT INTO agent_knowledge_bases
                            (agent_id, knowledge_base_id, is_active, created_at, updated_at)
                        VALUES (:agent_id, CAST(:kb_id AS uuid), true, NOW(), NOW())
                        ON CONFLICT (agent_id, knowledge_base_id)
                            DO UPDATE SET is_active = true, updated_at = NOW()
                    """),
                    {"agent_id": agent_id, "kb_id": spec.id},
                )
                assignments_created += result.rowcount or 0

        await session.commit()

    spec_count = len(specs)
    if kbs_upserted:
        logger.info(f"System KBs synced: {kbs_upserted}/{spec_count} upserted, {assignments_created} assignments")
    else:
        logger.info(f"System KBs: {spec_count} verified")

    specs_with_sources = [s for s in specs if s.source_path]
    if specs_with_sources:
        from pathlib import Path

        project_root = Path(__file__).resolve().parents[2]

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

        docs_ingested = 0
        for spec in specs_with_sources:
            if doc_counts.get(spec.id, 0) > 0:
                continue

            if not spec.source_path:
                continue

            try:
                from framework.knowledge.knowledge_base import KnowledgeBase

                kb = await KnowledgeBase.load_from_database(spec.id)
                if not kb:
                    continue
                if spec.config.get("source_type") == "website":
                    # source_paths/source_config were rehydrated by
                    # load_from_database() from the upserted row config above.
                    await kb.initialize()
                    indexed_documents = await kb.vector_db.list_documents()
                    if indexed_documents:
                        docs_ingested += 1
                        logger.info(
                            f"Auto-ingested website '{spec.source_path}' into '{spec.name}' "
                            f"({len(indexed_documents)} documents)"
                        )
                    else:
                        logger.warning(
                            f"Auto-ingestion of website '{spec.source_path}' for '{spec.name}' produced no documents"
                        )
                    continue

                source_file = project_root / spec.source_path
                if not source_file.exists():
                    logger.debug(f"System KB source not found: {source_file}")
                    continue

                if not kb._initialized:
                    await kb.initialize()
                result = await kb.add_content(path=str(source_file), force_reprocess=True)
                if result.get("status") in ("added", "updated"):
                    docs_ingested += 1
                    logger.info(
                        f"Auto-ingested '{spec.source_path}' into '{spec.name}' ({result.get('chunk_count', 0)} chunks)"
                    )
            except (RuntimeError, OSError, ValueError) as e:
                logger.warning(f"Failed to auto-ingest '{spec.source_path}' for '{spec.name}': {e}")

        if docs_ingested:
            logger.info(f"System KB auto-ingestion: {docs_ingested} documents indexed")

    return {"kbs_upserted": kbs_upserted, "kb_assignments_created": assignments_created}
