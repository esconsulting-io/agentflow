"""
System knowledge base registry.

``system_kb()`` registration calls populate ``SYSTEM_KB_SPECS`` at import time.
``sync_system_kbs(db)`` upserts those specs into ``knowledge_bases`` and
``agent_kbs`` — called automatically on startup and by seed scripts.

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

import json as _json
from dataclasses import dataclass, field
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
    "max_crawl_depth": 3,
    "max_crawl_pages": 20,
    "crawl_delay": 1.0,
    "exclude_patterns": None,
    "include_patterns": None,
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
        agents: Agent names to assign this KB to via ``agent_kbs``.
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
# ---------------------------------------------------------------------------

system_kb(
    id="a1b2c3d4-e5f6-7890-abcd-ef1234567890",
    name="Customer Success Playbook",
    description="Internal playbook for customer success best practices and workflows",
    agents=["MainAgent"],
    source_path="knowledge_bases/customer_success_playbook.txt",
    tags=["customer-success", "playbook"],
    icon="book-open",
    icon_color="green",
)

system_kb(
    id="b2c3d4e5-f6a7-8901-bcde-f12345678901",
    name="Mariana Tek Product Guide",
    description="Complete guide to Mariana Tek fitness studio management software",
    agents=["MainAgent"],
    source_path="knowledge_bases/mariana_tek_product_guide.txt",
    tags=["mariana-tek", "product-guide"],
    icon="document-text",
    icon_color="blue",
)

system_kb(
    id="c3d4e5f6-a7b8-9012-cdef-234567890123",
    name="Palantir Equity Research",
    description=(
        "Q4 2025 / FY 2025 equity research report covering financials,"
        " guidance, and valuation for Palantir Technologies (PLTR)"
    ),
    agents=["MainAgent"],
    source_path="knowledge_bases/palantir_equity_research.md",
    tags=["palantir", "equity-research", "financial-analysis"],
    icon="presentation-chart-bar",
    icon_color="indigo",
)

system_kb(
    id="d4e5f6a7-b8c9-0123-defa-345678901234",
    name="Palantir Competitive Landscape",
    description=(
        "2026 competitive analysis of Palantir's positioning in the enterprise AI platform market"
        " against hyperscalers, defense specialists, and data platforms"
    ),
    agents=["MainAgent"],
    source_path="knowledge_bases/palantir_competitive_landscape.md",
    tags=["palantir", "competitive-analysis", "market-research"],
    icon="chart-bar-square",
    icon_color="violet",
)

system_kb(
    id="e5f6a7b8-c9d0-1234-efab-456789012345",
    name="Palantir Expert Call Transcript",
    description="AlphaSights expert network call transcript with a former Palantir AIP implementation lead",
    agents=["MainAgent"],
    source_path="knowledge_bases/palantir_expert_call_transcript.md",
    tags=["palantir", "expert-network", "alphasights", "transcript"],
    icon="microphone",
    icon_color="amber",
)


# ---------------------------------------------------------------------------
# DB sync
# ---------------------------------------------------------------------------


async def sync_system_kbs(db: Any, *, overwrite: bool = False, dry_run: bool = False) -> dict[str, int]:
    """Sync ``SYSTEM_KB_SPECS`` into ``knowledge_bases`` and ``agent_kbs``.

    Args:
        overwrite: If True, update existing rows from code specs (seed scripts).
            If False (default/startup), only insert missing rows.
    """
    from sqlalchemy import text

    kbs_created = 0
    kbs_updated = 0
    assignments_created = 0
    agent_id_cache: dict[str, str | None] = {}

    async with db.async_session_factory() as session:
        for spec in SYSTEM_KB_SPECS.values():
            if dry_run:
                logger.info(f"[dry-run] Would sync KB: {spec.name} ({spec.id})")
                continue

            params = {
                "id": spec.id,
                "name": spec.name,
                "description": spec.description,
                "is_public": spec.is_public,
                "config": _json.dumps(spec.config),
            }

            if overwrite:
                existing = await session.scalar(
                    text("SELECT id FROM knowledge_bases WHERE id = CAST(:id AS uuid)"),
                    {"id": spec.id},
                )
                if existing:
                    await session.execute(
                        text("""
                            UPDATE knowledge_bases
                            SET name = :name, description = :description,
                                is_public = :is_public, config = CAST(:config AS jsonb),
                                is_active = true, updated_at = NOW()
                            WHERE id = CAST(:id AS uuid)
                        """),
                        params,
                    )
                    kbs_updated += 1
                else:
                    await session.execute(
                        text("""
                            INSERT INTO knowledge_bases
                                (id, name, description, is_public, config, is_active, created_at, updated_at)
                            VALUES
                                (CAST(:id AS uuid), :name, :description,
                                 :is_public, CAST(:config AS jsonb), true, NOW(), NOW())
                        """),
                        params,
                    )
                    kbs_created += 1
            else:
                result = await session.execute(
                    text("""
                        INSERT INTO knowledge_bases
                            (id, name, description, is_public, config, is_active, created_at, updated_at)
                        VALUES
                            (CAST(:id AS uuid), :name, :description,
                             :is_public, CAST(:config AS jsonb), true, NOW(), NOW())
                        ON CONFLICT (id) DO NOTHING
                    """),
                    params,
                )
                if result.rowcount:
                    kbs_created += 1

            for agent_name in spec.agents:
                if agent_name not in agent_id_cache:
                    agent_id_cache[agent_name] = await session.scalar(
                        text(
                            "SELECT agent_id FROM agents "
                            "WHERE name = :name AND implementation_type = 'system' AND is_active = true "
                            "LIMIT 1"
                        ),
                        {"name": agent_name},
                    )

                agent_id = agent_id_cache[agent_name]
                if not agent_id:
                    logger.warning(f"Agent '{agent_name}' not found, skipping KB assignment for '{spec.name}'")
                    continue

                if overwrite:
                    result = await session.execute(
                        text("""
                            INSERT INTO agent_kbs (agent_id, kb_id, is_active, created_at, updated_at)
                            VALUES (:agent_id, CAST(:kb_id AS uuid), true, NOW(), NOW())
                            ON CONFLICT (agent_id, kb_id) DO UPDATE SET is_active = true, updated_at = NOW()
                        """),
                        {"agent_id": agent_id, "kb_id": spec.id},
                    )
                else:
                    result = await session.execute(
                        text("""
                            INSERT INTO agent_kbs (agent_id, kb_id, is_active, created_at, updated_at)
                            VALUES (:agent_id, CAST(:kb_id AS uuid), true, NOW(), NOW())
                            ON CONFLICT (agent_id, kb_id) DO NOTHING
                        """),
                        {"agent_id": agent_id, "kb_id": spec.id},
                    )
                assignments_created += result.rowcount or 0

        if not dry_run:
            await session.commit()

    total = kbs_created + kbs_updated
    spec_count = len(SYSTEM_KB_SPECS)
    if total:
        logger.info(
            f"System KBs synced: {kbs_created} created, {kbs_updated} updated, {assignments_created} assignments"
        )
    else:
        logger.info(f"Loaded {spec_count} KBs")

    # Auto-ingest source files for system KBs with zero documents.
    # Only runs when real writes happened (not dry_run) and at least one spec has a source_path.
    specs_with_sources = [s for s in SYSTEM_KB_SPECS.values() if s.source_path]
    if not dry_run and specs_with_sources:
        from pathlib import Path

        project_root = Path(__file__).resolve().parents[2]

        # Single query: get doc counts for all system KB IDs at once
        spec_ids = [s.id for s in specs_with_sources]
        async with db.async_session_factory() as session:
            result = await session.execute(
                text("SELECT kb_id::text, COUNT(*) FROM kb_documents WHERE kb_id = ANY(:ids::uuid[]) GROUP BY kb_id"),
                {"ids": spec_ids},
            )
            doc_counts = {row[0]: row[1] for row in result.all()}

        docs_ingested = 0
        for spec in specs_with_sources:
            if doc_counts.get(spec.id, 0) > 0:
                continue

            source_file = project_root / spec.source_path
            if not source_file.exists():
                logger.debug(f"System KB source not found: {source_file}")
                continue

            try:
                from framework.knowledge.knowledge_base import KnowledgeBase

                kb = await KnowledgeBase.load_from_database(spec.id)
                if not kb:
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

    return {"kbs_created": kbs_created, "kbs_updated": kbs_updated, "kb_assignments_created": assignments_created}
