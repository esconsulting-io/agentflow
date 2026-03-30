#!/usr/bin/env python3
"""
Auto-discover and seed system agents from decorated classes.

This script scans the agents/ directory for classes decorated with @sub_agent,
extracts their configuration from the _agent_config attribute, and upserts them
to the database as system agents.

Usage:
    python scripts/seed_system_agents.py

This should be run during deployment, after database migrations.
"""

import argparse
import asyncio
import importlib
import os
import pkgutil
import sys
from pathlib import Path
from typing import Any

# Add project root to path for imports
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from framework.knowledge.constants import DEFAULT_CHUNK_SIZE
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


# Stable agent IDs from migrations - these are the source of truth
# New agents should generate new UUIDs
AGENT_IDS = {
    "MainAgent": "314c9222-262c-4110-822f-f81e34b7859f",
    "MeetingsAgent": "038f1be6-fe25-4fc2-af2b-6c9666705ec1",
    "SalesforceAgent": "7fa82919-7a1f-4a8e-ab07-7ab97498d2ed",
    "WordOfTheDayAgent": "d7908fea-8020-4832-be39-7e329947662e",
    "EmailsAgent": "a8f3c521-9d4e-4f2a-b8c7-1e6d5a4b9f3c",
    "RecordsAgent": "beab2b99-2910-41b1-ac20-d97128819c39",
    "TasksAgent": "962341f9-0471-476f-84dd-3e3bd3c32cb0",
    "ResearchAgent": "3f26857d-3c31-46ee-aabb-c48cc1738f95",
    "SubAgent": "b4c7e2a1-5f38-4d91-9e6b-8a2c3d7f1e50",
}

# Some code classes intentionally map to a different persisted DB agent name.
# Example: SecretAgent implements the WordOfTheDayAgent record in the DB.
AGENT_NAME_ALIASES: dict[str, str] = {
    "SecretAgent": "WordOfTheDayAgent",
    "GeneralSubAgent": "SubAgent",
}


# Default icons for agents without explicit icons
DEFAULT_ICONS = {
    "MainAgent": "command-line",
    "MeetingsAgent": "google_calendar",
    "SalesforceAgent": "salesforce",
    "WordOfTheDayAgent": "book-open",
    "EmailsAgent": "gmail",
    "RecordsAgent": "table_cells",
    "TasksAgent": "clipboard-document-check",
    "ResearchAgent": "magnifying_glass",
    "SubAgent": "cpu-chip",
}

# System knowledge bases with stable UUIDs.
# These are seeded into the knowledge_bases table and assigned to MainAgent via agent_kbs.
_DEFAULT_KB_CONFIG = {
    "source_type": "file",
    "chunk_size": DEFAULT_CHUNK_SIZE,
    "overlap_percentage": 0.15,
    "chunking_strategy": None,
    "vector_db_type": "pgvector",
    "group": "Knowledge Bases",
    "icon_variant": "outline",
    "animation_type": "none",
    # Contextual retrieval defaults
    "contextual_model": None,
    "contextual_mode": "field",
    "contextual_batch_size": 10,
    "context_max_chars": 320,
    # Multi-vector / reranking
    "enrichment_schema": None,
    "reranker_model": None,
    "reranker_top_n": 10,
    "multi_vector_fields": None,
    "default_title_alpha": None,
    "default_field_alphas": None,
    # Query processing
    "query_processor_config": None,
    # Website crawling
    "max_crawl_depth": 3,
    "max_crawl_pages": 20,
    "crawl_delay": 1.0,
    "exclude_patterns": None,
    "include_patterns": None,
}

SYSTEM_KBS = {
    "Customer Success Playbook": {
        "id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        "description": "Internal playbook for customer success best practices and workflows",
        "is_public": True,
        "config": {
            **_DEFAULT_KB_CONFIG,
            "tags": ["customer-success", "playbook"],
            "icon": "book-open",
            "icon_color": "green",
        },
    },
    "Mariana Tek Product Guide": {
        "id": "b2c3d4e5-f6a7-8901-bcde-f12345678901",
        "description": "Complete guide to Mariana Tek fitness studio management software",
        "is_public": True,
        "config": {
            **_DEFAULT_KB_CONFIG,
            "tags": ["mariana-tek", "product-guide"],
            "icon": "document-text",
            "icon_color": "blue",
        },
    },
}

# Which agents get system KBs assigned via agent_kbs
SYSTEM_KB_AGENT_ASSIGNMENTS = {
    "MainAgent": list(SYSTEM_KBS.keys()),
}


def discover_agent_classes() -> list[tuple[str, type, dict[str, Any]]]:
    """
    Auto-discover all @sub_agent decorated classes in the agents/ directory.

    Returns:
        List of tuples: (module_name, class, config_dict)
    """
    discovered = []

    # Import the agents package
    import agents

    # Scan all modules in agents/
    for _, module_name, _ in pkgutil.iter_modules(agents.__path__):
        if module_name.startswith("_"):
            continue

        try:
            module = importlib.import_module(f"agents.{module_name}")

            # Find classes with _agent_config (decorated with @sub_agent)
            for name, obj in vars(module).items():
                if not isinstance(obj, type):
                    continue

                # Check for _agent_config attribute (set by @agent/@sub_agent decorator)
                config = getattr(obj, "_agent_config", None)
                if config is None:
                    continue
                if hasattr(config, "model_dump"):
                    discovered.append((module_name, obj, config.model_dump()))
                    logger.info(f"Discovered agent: {name} from {module_name}")
                elif isinstance(config, dict):
                    discovered.append((module_name, obj, config))
                    logger.info(f"Discovered agent: {name} from {module_name}")

        except Exception as e:
            logger.warning(f"Failed to import agents.{module_name}: {e}")

    return discovered


def build_agent_data(cls: type, config: dict[str, Any]) -> dict[str, Any]:
    """
    Build agent data dictionary from class and config.

    Args:
        cls: The agent class
        config: The _agent_config dictionary from the decorator

    Returns:
        Dictionary ready for database upsert
    """
    raw_name = config.get("name") or cls.__name__
    agent_name = AGENT_NAME_ALIASES.get(raw_name, raw_name)

    # Prefer stable IDs when known. Otherwise rely on name-based upsert.
    agent_id = AGENT_IDS.get(agent_name)

    # Get icon with fallback
    icon = config.get("icon") or DEFAULT_ICONS.get(agent_name, "cog")

    # Set icon_type with minimal, brand-correct defaults
    icon_type = config.get("icon_type", "heroicon")
    if agent_name == "EmailsAgent" and icon == "gmail" and icon_type == "heroicon":
        icon_type = "custom"

    agent_data: dict[str, Any] = {
        "name": agent_name,
        "description": config.get("description", f"System agent: {agent_name}"),
        "icon": icon,
        "icon_type": icon_type,
        "system_prompt": config.get("system_prompt"),
        "custom_instructions": config.get("custom_instructions"),
        "implementation_type": "system",
        "is_active": True,
        # Capability flags
        "enable_planning": config.get("enable_planning", False),
        "enable_reflection": config.get("enable_reflection", False),
        "enable_retrieval": config.get("enable_retrieval", False),
        "knowledge_bases": config.get("knowledge_bases"),
        # LLM config
        "llm_config": _build_llm_config(config),
        # Defaults
        "max_turns": config.get("max_turns", 10),
        "max_reflection_attempts": config.get("max_reflection_attempts", 3),
    }
    if agent_id:
        agent_data["agent_id"] = agent_id
    return agent_data


async def _sync_agent_relationships(
    *,
    db: Any,
    parent_agent_name: str,
    child_agent_names: list[str],
    dry_run: bool,
    rebuild: bool,
) -> dict[str, int]:
    """
    Ensure a parent agent has sub-agent relationships to the provided child agents.
    Only touches relationships where the child is a system agent.
    """
    if not hasattr(db, "async_session_factory"):
        raise RuntimeError("Database does not support async_session_factory; cannot sync relationships.")

    from sqlalchemy import text

    async with db.async_session_factory() as session:
        parent_id = await session.scalar(
            text(
                """
                SELECT agent_id
                FROM agents
                WHERE name = :name AND implementation_type = 'system' AND is_active = true
                LIMIT 1
                """
            ),
            {"name": parent_agent_name},
        )
        if not parent_id:
            raise RuntimeError(f"{parent_agent_name} not found (system agent). Run migrations first.")

        # Resolve desired child IDs (system agents only)
        desired_child_ids: list[str] = []
        for child_name in child_agent_names:
            child_id = await session.scalar(
                text(
                    """
                    SELECT agent_id
                    FROM agents
                    WHERE name = :name AND implementation_type = 'system'
                    LIMIT 1
                    """
                ),
                {"name": child_name},
            )
            if child_id:
                desired_child_ids.append(str(child_id))

        deleted = 0
        created = 0

        if rebuild:
            # Delete existing system sub-agent relationships for MainAgent, then reinsert desired.
            if not dry_run:
                result = await session.execute(
                    text(
                        """
                        DELETE FROM agent_subagents asub
                        USING agents a
                        WHERE asub.parent_id = :parent_id
                          AND asub.child_id = a.agent_id
                          AND a.implementation_type = 'system'
                        """
                    ),
                    {"parent_id": parent_id},
                )
                deleted = result.rowcount or 0

        for child_id in desired_child_ids:
            if dry_run:
                continue
            result = await session.execute(
                text(
                    """
                    INSERT INTO agent_subagents (parent_id, child_id)
                    VALUES (:parent_id, :child_id)
                    ON CONFLICT (parent_id, child_id) DO NOTHING
                    """
                ),
                {"parent_id": parent_id, "child_id": child_id},
            )
            created += result.rowcount or 0

        if not dry_run:
            await session.commit()

        return {"relationships_created": created, "relationships_deleted": deleted}


def _build_llm_config(config: dict[str, Any]) -> dict[str, Any]:
    """Build LLM config from decorator config."""
    llm_config = config.get("llm_config") or {}

    # Add individual LLM params if specified
    if config.get("reasoning_effort"):
        llm_config["reasoning_effort"] = config["reasoning_effort"]
    if config.get("max_tokens"):
        llm_config["max_tokens"] = config["max_tokens"]
    if config.get("top_p") is not None:
        llm_config["top_p"] = config["top_p"]
    if config.get("frequency_penalty") is not None:
        llm_config["frequency_penalty"] = config["frequency_penalty"]
    if config.get("presence_penalty") is not None:
        llm_config["presence_penalty"] = config["presence_penalty"]

    return llm_config




async def _sync_agent_counts(*, db: Any, dry_run: bool) -> dict[str, int]:
    """
    Compute and update tool_count and sub_agent_count for all system agents.

    Queries the agent_tools and agent_subagents tables to get accurate counts,
    then updates the agents table.

    Returns:
        Summary with counts_updated
    """
    if not hasattr(db, "async_session_factory"):
        raise RuntimeError("Database does not support async_session_factory")

    from sqlalchemy import text

    updated = 0

    async with db.async_session_factory() as session:
        # Get tool counts per agent from agent_tools junction table
        tool_count_rows = await session.execute(
            text("""
                SELECT agent_id, COUNT(*) as count
                FROM agent_tools
                WHERE is_active = true
                GROUP BY agent_id
            """)
        )
        tool_counts = {str(row.agent_id): row.count for row in tool_count_rows}

        # Get sub_agent counts (children of each parent)
        sub_agent_count_rows = await session.execute(
            text("""
                SELECT parent_id, COUNT(*) as count
                FROM agent_subagents
                GROUP BY parent_id
            """)
        )
        sub_agent_counts = {str(row.parent_id): row.count for row in sub_agent_count_rows}

        # Get all system agents
        agents_result = await session.execute(
            text("SELECT agent_id FROM agents WHERE implementation_type = 'system'")
        )
        agent_ids = [str(row.agent_id) for row in agents_result]

        # Update each agent's counts
        for agent_id in agent_ids:
            tool_count = tool_counts.get(agent_id, 0)
            sub_agent_count = sub_agent_counts.get(agent_id, 0)

            if dry_run:
                logger.debug(f"[dry-run] Would set counts for {agent_id}: tools={tool_count}, sub_agents={sub_agent_count}")
                continue

            await session.execute(
                text("""
                    UPDATE agents
                    SET tool_count = :tool_count, sub_agent_count = :sub_agent_count
                    WHERE agent_id = :agent_id
                """),
                {"tool_count": tool_count, "sub_agent_count": sub_agent_count, "agent_id": agent_id}
            )
            updated += 1

        if not dry_run:
            await session.commit()
            logger.info(f"✓ Updated counts for {updated} agents")

    return {"counts_updated": updated}


async def _seed_system_knowledge_bases(
    *,
    db: Any,
    dry_run: bool,
) -> dict[str, int]:
    """
    Ensure system knowledge bases exist in the knowledge_bases table
    and are assigned to the correct agents via agent_kbs.
    """
    if not hasattr(db, "async_session_factory"):
        raise RuntimeError("Database does not support async_session_factory")

    from sqlalchemy import text

    kbs_created = 0
    kbs_updated = 0
    assignments_created = 0

    async with db.async_session_factory() as session:
        # Upsert each system KB
        for kb_name, kb_def in SYSTEM_KBS.items():
            kb_id = kb_def["id"]

            if dry_run:
                logger.info(f"[dry-run] Would upsert KB: {kb_name} ({kb_id})")
                continue

            # Check if it exists
            existing = await session.scalar(
                text("SELECT id FROM knowledge_bases WHERE id = CAST(:id AS uuid)"),
                {"id": kb_id},
            )

            if existing:
                # Update mutable fields
                await session.execute(
                    text("""
                        UPDATE knowledge_bases
                        SET name = :name,
                            description = :description,
                            is_public = :is_public,
                            config = CAST(:config AS jsonb),
                            is_active = true,
                            updated_at = NOW()
                        WHERE id = CAST(:id AS uuid)
                    """),
                    {
                        "id": kb_id,
                        "name": kb_name,
                        "description": kb_def["description"],
                        "is_public": kb_def["is_public"],
                        "config": __import__("json").dumps(kb_def["config"]),
                    },
                )
                kbs_updated += 1
                logger.info(f"✓ Updated KB: {kb_name}")
            else:
                await session.execute(
                    text("""
                        INSERT INTO knowledge_bases (id, name, description, is_public, config, is_active, created_at, updated_at)
                        VALUES (CAST(:id AS uuid), :name, :description, :is_public, CAST(:config AS jsonb), true, NOW(), NOW())
                    """),
                    {
                        "id": kb_id,
                        "name": kb_name,
                        "description": kb_def["description"],
                        "is_public": kb_def["is_public"],
                        "config": __import__("json").dumps(kb_def["config"]),
                    },
                )
                kbs_created += 1
                logger.info(f"✓ Created KB: {kb_name}")

        # Assign KBs to agents via agent_kbs
        for agent_name, kb_names in SYSTEM_KB_AGENT_ASSIGNMENTS.items():
            agent_id = await session.scalar(
                text("""
                    SELECT agent_id FROM agents
                    WHERE name = :name AND implementation_type = 'system' AND is_active = true
                    LIMIT 1
                """),
                {"name": agent_name},
            )
            if not agent_id:
                logger.warning(f"Agent '{agent_name}' not found, skipping KB assignments")
                continue

            for kb_name in kb_names:
                kb_def = SYSTEM_KBS.get(kb_name)
                if not kb_def:
                    continue

                if dry_run:
                    logger.info(f"[dry-run] Would assign KB '{kb_name}' to {agent_name}")
                    continue

                result = await session.execute(
                    text("""
                        INSERT INTO agent_kbs (agent_id, kb_id, is_active, created_at, updated_at)
                        VALUES (:agent_id, CAST(:kb_id AS uuid), true, NOW(), NOW())
                        ON CONFLICT (agent_id, kb_id) DO UPDATE SET is_active = true, updated_at = NOW()
                    """),
                    {"agent_id": str(agent_id), "kb_id": kb_def["id"]},
                )
                assignments_created += result.rowcount or 0

        if not dry_run:
            await session.commit()

    total = kbs_created + kbs_updated
    if total:
        logger.info(f"✓ KBs seeded: {kbs_created} created, {kbs_updated} updated, {assignments_created} agent_kbs assignments")

    return {
        "kbs_created": kbs_created,
        "kbs_updated": kbs_updated,
        "kb_assignments_created": assignments_created,
    }


async def seed_agents(
    *,
    dry_run: bool = False,
    sync_relationships: bool = False,
    rebuild_relationships: bool = False,
) -> dict[str, Any]:
    """
    Main function to discover and seed all system agents.

    Returns:
        Summary of seeding results
    """
    from framework.database.connection import get_database

    logger.info("Starting system agent seeding...")

    # Discover all decorated agent classes
    discovered = discover_agent_classes()
    logger.info(f"Discovered {len(discovered)} agent classes")

    if not discovered:
        logger.warning("No agent classes found with @sub_agent decorator")
        return {"discovered": 0, "seeded": 0, "errors": []}

    # Connect to database
    db = await get_database()
    if not db:
        raise RuntimeError("Database connection not available. Set DATABASE_URL environment variable.")

    results = {
        "discovered": len(discovered),
        "seeded": 0,
        "updated": 0,
        "errors": [],
    }

    # Seed each agent
    for _module_name, cls, config in discovered:
        try:
            agent_data = build_agent_data(cls, config)
            agent_name = agent_data["name"]

            # Safety: never overwrite user-created agents via name collision.
            existing_by_name = await db.get_agent_by_name(agent_name)
            if existing_by_name and getattr(existing_by_name, "implementation_type", "user") != "system":
                logger.warning(
                    f"Skipping '{agent_name}': existing agent with same name is not a system agent."
                )
                continue

            # Check if agent exists (prefer ID when known, else by name)
            existing = None
            if agent_data.get("agent_id"):
                existing = await db.get_agent(agent_data["agent_id"])
            else:
                existing = existing_by_name

            # Upsert to database
            if dry_run:
                logger.info(f"[dry-run] Would upsert agent: {agent_name}")
                result = None
            else:
                result = await db.upsert_agent(agent_data)

            if existing:
                results["updated"] += 1
                logger.info(f"✓ Updated agent: {agent_name}")
            else:
                results["seeded"] += 1
                logger.info(f"✓ Created agent: {agent_name}")

        except Exception as e:
            error_msg = f"Failed to seed {cls.__name__}: {e}"
            results["errors"].append(error_msg)
            logger.error(f"✗ {error_msg}")

    if sync_relationships:
        try:
            from framework.agents.sub_agent import SubAgent
            child_names = [
                build_agent_data(cls, cfg)["name"]
                for _, cls, cfg in discovered
                if issubclass(cls, SubAgent)
                and "MainAgent" in (
                    getattr(cls, "_sub_agent_registration", {}).get(
                        "target_master_agent_names", []
                    )
                )
            ]
            rel_stats = await _sync_agent_relationships(
                db=db,
                parent_agent_name="MainAgent",
                child_agent_names=child_names,
                dry_run=dry_run,
                rebuild=rebuild_relationships,
            )
            results.update(rel_stats)

            # SubAgent gets the same sub-agents as MainAgent (minus itself).
            sub_agent_children = [n for n in child_names if n != "SubAgent"]
            if sub_agent_children:
                await _sync_agent_relationships(
                    db=db,
                    parent_agent_name="SubAgent",
                    child_agent_names=sub_agent_children,
                    dry_run=dry_run,
                    rebuild=rebuild_relationships,
                )
        except Exception as e:
            error_msg = f"Failed to sync agent relationships: {e}"
            results["errors"].append(error_msg)
            logger.error(f"✗ {error_msg}")

    # Seed system knowledge bases and agent_kbs assignments
    if sync_relationships:
        try:
            kb_stats = await _seed_system_knowledge_bases(db=db, dry_run=dry_run)
            results.update(kb_stats)
        except Exception as e:
            error_msg = f"Failed to seed knowledge bases: {e}"
            results["errors"].append(error_msg)
            logger.error(f"✗ {error_msg}")

    # Sync tool_count and sub_agent_count for all system agents
    try:
        count_stats = await _sync_agent_counts(db=db, dry_run=dry_run)
        results.update(count_stats)
    except Exception as e:
        error_msg = f"Failed to sync agent counts: {e}"
        results["errors"].append(error_msg)
        logger.error(f"✗ {error_msg}")

    # Summary
    logger.info("\n=== Seeding Complete ===")
    logger.info(f"Discovered: {results['discovered']}")
    logger.info(f"Created: {results['seeded']}")
    logger.info(f"Updated: {results['updated']}")
    if results["errors"]:
        logger.error(f"Errors: {len(results['errors'])}")
        for err in results["errors"]:
            logger.error(f"  - {err}")

    return results


async def main():
    """Entry point for the script."""
    # Load environment variables
    from dotenv import load_dotenv
    load_dotenv()

    parser = argparse.ArgumentParser(
        description="Seed/sync system agents from code (@sub_agent configs)."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would change without writing to DB.",
    )
    parser.add_argument(
        "--sync-relationships",
        action="store_true",
        help="Ensure MainAgent has sub_agent relationships to discovered system/code agents.",
    )
    parser.add_argument(
        "--rebuild-relationships",
        action="store_true",
        help="When syncing relationships, prune MainAgent's system/code sub_agent relationships first.",
    )
    args = parser.parse_args()

    # Check for DATABASE_URL
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL environment variable not set")
        logger.info("Set DATABASE_URL to your PostgreSQL connection string")
        sys.exit(1)

    try:
        if args.rebuild_relationships and not args.sync_relationships:
            logger.error("--rebuild-relationships requires --sync-relationships")
            sys.exit(1)

        results = await seed_agents(
            dry_run=args.dry_run,
            sync_relationships=args.sync_relationships,
            rebuild_relationships=args.rebuild_relationships,
        )

        # Exit with error code if there were failures
        if results["errors"]:
            sys.exit(1)

    except Exception as e:
        logger.error(f"Seeding failed: {e}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())

