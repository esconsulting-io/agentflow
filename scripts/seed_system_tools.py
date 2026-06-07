#!/usr/bin/env python3
"""
Auto-discover and seed system tools from decorated functions.

This script scans the tools/ directory for functions decorated with @tool,
extracts their configuration, and upserts them to the database as system tools.

Usage:
    uv run python scripts/seed_system_tools.py

This should be run during deployment, after database migrations and agent seeding.
"""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
import asyncio
import json
import os
from typing import Any
import uuid

from sqlalchemy import text

from framework.logging.enhanced_logger import get_logger
from framework.services.tool_service import ToolService
from framework.tools.discovery import ToolDiscoveryError, import_tool_modules
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()


def _make_jsonable(value: Any) -> Any:
    """Convert a value into something JSON-serializable."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if value is Ellipsis:
        return None
    if isinstance(value, dict):
        return {str(k): _make_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_make_jsonable(v) for v in value]
    if isinstance(value, set):
        return [_make_jsonable(v) for v in sorted(value, key=lambda x: str(x))]
    if hasattr(value, "model_dump"):
        return _make_jsonable(value.model_dump())
    return str(value)


def _ensure_jsonable(value: Any) -> Any:
    """Ensure a structure can be JSON-serialized (best-effort)."""
    safe = _make_jsonable(value)
    try:
        json.dumps(safe)
        return safe
    except TypeError:
        return str(safe)


def get_registered_tools() -> list[dict[str, Any]]:
    """
    Get all tools from the global tool registry with their configurations.
    """
    from framework.registry import tool_registry

    tools = tool_registry.list_all_tools()
    tool_data = []

    # Get the tool-to-agent mapping from the registry
    tool_target_agents = tool_registry._tool_target_agents

    for tool in tools:
        # Get target agent from registry's _tool_target_agents mapping
        target_agents = tool_target_agents.get(tool.name, set())
        target_agent_names = sorted(target_agents) if target_agents else []

        # Build configuration dict
        config = {
            "tags": getattr(tool, "tags", []),
            "group": getattr(tool, "group", None),
            "icon": getattr(tool, "icon", None),
            "icon_type": getattr(tool, "icon_type", None),
            "icon_color": getattr(tool, "icon_color", None),
            "icon_variant": getattr(tool, "icon_variant", None),
        }
        if target_agent_names:
            # Persist targeting in DB so a UI can explain availability, even though runtime
            # routing still comes from the in-memory registry.
            config["target_agents"] = target_agent_names

        # Get approval config if present
        approval_config = getattr(tool, "approval_config", None)
        if approval_config:
            config["approval_config"] = {
                "enabled": getattr(approval_config, "enabled", False),
                "timeout": getattr(approval_config, "timeout_seconds", 300),
            }

        config = _ensure_jsonable(config)

        tool_data.append(
            {
                "name": tool.name,
                "description": tool.description or f"Tool: {tool.name}",
                # Resolve agent_id per-tenant at seed time. Keep names here.
                "target_agent_names": target_agent_names,
                "configuration": config,
                "is_system_tool": True,
                "tool_type": _infer_tool_type(tool),
            }
        )

    return tool_data


def _infer_tool_type(tool) -> str:
    """Infer tool type from tool attributes."""
    tags = getattr(tool, "tags", [])
    group = getattr(tool, "group", "")
    name = tool.name.lower()

    # Check tags first
    if "internal" in tags:
        return "internal"
    if "research" in tags:
        return "research"
    if "integration" in tags:
        return "integration"

    # Check group
    group_lower = (group or "").lower()
    if "salesforce" in group_lower:
        return "integration"
    if "meeting" in group_lower or "calendar" in group_lower:
        return "integration"
    if "email" in group_lower:
        return "integration"
    if "research" in group_lower:
        return "research"

    # Check name patterns
    if any(x in name for x in ["search", "query", "fetch", "get"]):
        return "utility"
    if any(x in name for x in ["create", "update", "delete", "send"]):
        return "action"

    return "custom"


async def _upsert_system_tool(*, db: Any, tool_data: dict[str, Any]) -> None:
    """Upsert a system tool row by name (globally unique).

    System tools are seeded from decorator metadata, so the canonical
    user-tool path on ``ToolService`` (which enforces ``is_system_tool=False``
    on create and ``PermissionError`` on update) doesn't fit. The seed
    script issues its own ``INSERT ... ON CONFLICT (name) DO UPDATE``
    against the ``tools`` table.
    """
    now = utc_now_naive()
    metadata_value = tool_data.get("metadata")
    if metadata_value is None:
        metadata_value = {}
    if not isinstance(metadata_value, dict):
        raise ValueError("System tool metadata must be a JSON object")
    metadata_json = json.dumps(metadata_value)
    async with db.async_session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO tools (
                    id, name, description, function_code, configuration,
                    is_system_tool, tool_type, created_at, updated_at,
                    is_active, extra_metadata
                )
                VALUES (
                    :id, :name, :description, :function_code,
                    CAST(:configuration AS jsonb),
                    :is_system_tool, :tool_type, :created_at, :updated_at,
                    :is_active, CAST(:metadata AS jsonb)
                )
                ON CONFLICT (name) DO UPDATE SET
                    description = EXCLUDED.description,
                    function_code = EXCLUDED.function_code,
                    configuration = EXCLUDED.configuration,
                    is_system_tool = EXCLUDED.is_system_tool,
                    tool_type = EXCLUDED.tool_type,
                    updated_at = EXCLUDED.updated_at,
                    is_active = EXCLUDED.is_active,
                    extra_metadata = EXCLUDED.extra_metadata
                """
            ),
            {
                "id": str(uuid.uuid4()),
                "name": tool_data["name"],
                "description": tool_data.get("description"),
                "function_code": tool_data.get("function_code"),
                "configuration": json.dumps(tool_data.get("configuration") or {}),
                "is_system_tool": tool_data.get("is_system_tool", True),
                "tool_type": tool_data.get("tool_type", "custom"),
                "created_at": now,
                "updated_at": now,
                "is_active": tool_data.get("is_active", True),
                "metadata": metadata_json,
            },
        )
        await session.commit()


async def _prune_missing_system_tools(*, db: Any, active_tool_names: set[str]) -> dict[str, int]:
    """
    Deactivate system tools and agent assignments that are no longer present in code.
    """
    async with db.async_session_factory() as session:
        # Identify stale system tools first so we can deactivate matching assignments.
        stale_tool_rows = await session.execute(
            text(
                """
                SELECT name
                FROM tools
                WHERE is_system_tool = true
                  AND is_active = true
                  AND NOT (name = ANY(:active_names))
                """
            ),
            {"active_names": list(active_tool_names)},
        )
        stale_tool_names = [row.name for row in stale_tool_rows.fetchall()]

        tools_deactivated = 0
        assignments_deactivated = 0

        if stale_tool_names:
            tools_result = await session.execute(
                text(
                    """
                    UPDATE tools
                    SET is_active = false, updated_at = CURRENT_TIMESTAMP
                    WHERE is_system_tool = true
                      AND is_active = true
                      AND name = ANY(:stale_names)
                    """
                ),
                {"stale_names": stale_tool_names},
            )
            tools_deactivated = tools_result.rowcount or 0

            assignments_result = await session.execute(
                text(
                    """
                    UPDATE agent_tools
                    SET is_active = false, updated_at = CURRENT_TIMESTAMP
                    WHERE is_active = true
                      AND tool_name = ANY(:stale_names)
                    """
                ),
                {"stale_names": stale_tool_names},
            )
            assignments_deactivated = assignments_result.rowcount or 0

        await session.commit()
        return {
            "tools_deactivated": tools_deactivated,
            "assignments_deactivated": assignments_deactivated,
        }


async def seed_tools(*, prune_missing: bool = False) -> dict[str, Any]:
    """
    Main function to discover and seed all system tools.
    """
    from framework.database.connection import get_database

    logger.info("Starting system tool seeding...")

    # Discover and import tool modules. The shared scanner is strict by default:
    # a partial tool registry is worse than a failed seed.
    discovery = import_tool_modules("tools")
    logger.info(f"Discovered and imported {discovery.loaded_count} tool modules")

    # Get all registered tools
    tools = get_registered_tools()
    logger.info(f"Found {len(tools)} tools in registry")

    if not tools:
        logger.warning("No tools found in registry")
        return {
            "modules_discovered": discovery.loaded_count,
            "modules_imported": discovery.loaded_count,
            "tools_found": 0,
            "tools_seeded": 0,
            "errors": [],
        }

    # Connect to database
    db = await get_database()
    if not db:
        raise RuntimeError("Database connection not available. Set DATABASE_URL environment variable.")

    results = {
        "modules_discovered": discovery.loaded_count,
        "modules_imported": discovery.loaded_count,
        "tools_found": len(tools),
        "tools_seeded": 0,
        "tools_updated": 0,
        "tools_pruned": 0,
        "assignments_pruned": 0,
        "errors": [],
    }

    # Seed each tool
    for tool_data in tools:
        try:
            target_agent_names: list[str] = tool_data.get("target_agent_names") or []

            # Check if tool exists (by name, globally unique)
            existing = await ToolService.get_tool_by_name(tool_data["name"])
            if existing and not existing.is_system_tool:
                logger.warning(
                    f"Skipping system tool '{tool_data['name']}': existing tool with same name is not a system tool."
                )
                continue

            # Upsert tool to database (no agent_id needed)
            await _upsert_system_tool(db=db, tool_data=tool_data)

            if existing:
                results["tools_updated"] += 1
                logger.debug(f"✓ Updated tool: {tool_data['name']}")
            else:
                results["tools_seeded"] += 1
                logger.debug(f"✓ Created tool: {tool_data['name']}")

            # Assign tool to target agents via agent_tools junction table
            for agent_name in target_agent_names:
                agent = await db.get_agent_by_name(agent_name)
                if agent:
                    await db.assign_tool_to_agent(agent.id, tool_data["name"])
                else:
                    logger.warning(f"Agent '{agent_name}' not found for tool '{tool_data['name']}'")

        except (RuntimeError, ValueError, OSError) as e:
            error_msg = f"Failed to seed {tool_data['name']}: {e}"
            results["errors"].append(error_msg)
            logger.error(f"✗ {error_msg}")

    if prune_missing:
        active_tool_names = {tool_data["name"] for tool_data in tools}
        prune_stats = await _prune_missing_system_tools(db=db, active_tool_names=active_tool_names)
        results["tools_pruned"] = prune_stats["tools_deactivated"]
        results["assignments_pruned"] = prune_stats["assignments_deactivated"]
        logger.info(
            "Pruned missing system tools: "
            f"{results['tools_pruned']} tools, {results['assignments_pruned']} agent assignments"
        )

    # Summary
    logger.info("\n=== Tool Seeding Complete ===")
    logger.info(f"Modules discovered: {results['modules_discovered']}")
    logger.info(f"Modules imported: {results['modules_imported']}")
    logger.info(f"Tools found: {results['tools_found']}")
    logger.info(f"Tools created: {results['tools_seeded']}")
    logger.info(f"Tools updated: {results['tools_updated']}")
    if prune_missing:
        logger.info(f"Tools pruned: {results['tools_pruned']}")
        logger.info(f"Assignments pruned: {results['assignments_pruned']}")
    if results["errors"]:
        logger.error(f"Errors: {len(results['errors'])}")
        for err in results["errors"]:
            logger.error(f"  - {err}")

    return results


async def main():
    """Entry point for the script."""
    from dotenv import load_dotenv

    load_dotenv()

    parser = argparse.ArgumentParser(description="Seed system tools from code.")
    parser.add_argument(
        "--prune-missing",
        action="store_true",
        help="Deactivate system tools (and agent assignments) that no longer exist in code.",
    )
    args = parser.parse_args()

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL environment variable not set")
        logger.info("Set DATABASE_URL to your PostgreSQL connection string")
        sys.exit(1)

    try:
        results = await seed_tools(prune_missing=args.prune_missing)

        if results["errors"]:
            sys.exit(1)

    except (ToolDiscoveryError, RuntimeError, ValueError, OSError) as e:
        logger.error(f"Tool seeding failed: {e}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
