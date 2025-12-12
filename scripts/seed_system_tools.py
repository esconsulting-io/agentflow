#!/usr/bin/env python3
"""
Auto-discover and seed system tools from decorated functions.

This script scans the tools/ directory for functions decorated with @tool,
extracts their configuration, and upserts them to the database as system tools.

Usage:
    python scripts/seed_system_tools.py

This should be run during deployment, after database migrations and agent seeding.
"""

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

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


# Default agent ID for tools that don't specify a target
# This is the MainAgent UUID from migration 002
DEFAULT_AGENT_ID = "314c9222-262c-4110-822f-f81e34b7859f"

# Agent name to ID mapping
AGENT_NAME_TO_ID = {
    "MasterAgent": "314c9222-262c-4110-822f-f81e34b7859f",
    "MainAgent": "314c9222-262c-4110-822f-f81e34b7859f",
    "MeetingsAgent": "038f1be6-fe25-4fc2-af2b-6c9666705ec1",
    "SalesforceAgent": "7fa82919-7a1f-4a8e-ab07-7ab97498d2ed",
    "SecretAgent": "d7908fea-8020-4832-be39-7e329947662e",
    "WordOfTheDayAgent": "d7908fea-8020-4832-be39-7e329947662e",
    "EmailsAgent": "a8f3c521-9d4e-4f2a-b8c7-1e6d5a4b9f3c",
    "TasksAgent": "b9e4d632-0e5f-5g3b-c9d8-2f7e6b5c0g4d",
}


def discover_tool_modules() -> list[str]:
    """
    Discover all tool modules in the tools/ directory.
    
    Returns:
        List of module paths (e.g., 'tools.meetings.meetings_tools')
    """
    discovered = []
    
    import tools
    
    def scan_package(package, prefix: str = "tools"):
        """Recursively scan package for modules."""
        for _, module_name, is_pkg in pkgutil.iter_modules(package.__path__):
            if module_name.startswith("_"):
                continue
                
            full_name = f"{prefix}.{module_name}"
            
            if is_pkg:
                try:
                    subpkg = importlib.import_module(full_name)
                    scan_package(subpkg, full_name)
                except Exception as e:
                    logger.warning(f"Failed to import package {full_name}: {e}")
            else:
                discovered.append(full_name)
    
    scan_package(tools)
    return discovered


def import_tool_modules(modules: list[str]) -> dict[str, Any]:
    """
    Import tool modules to trigger @tool decorator registration.
    """
    results = {}
    
    for module_path in modules:
        try:
            module = importlib.import_module(module_path)
            results[module_path] = {"status": "success", "module": module}
            logger.debug(f"Imported {module_path}")
        except Exception as e:
            results[module_path] = {"status": "error", "error": str(e)}
            logger.warning(f"Failed to import {module_path}: {e}")
    
    return results


def get_registered_tools() -> list[dict[str, Any]]:
    """
    Get all tools from the global tool registry with their configurations.
    """
    from framework.registry import global_tool_registry
    
    tools = global_tool_registry.list_all_tools()
    tool_data = []
    
    for tool in tools:
        # Get target agent from tool's target_agent attribute or registration info
        target_agent_name = getattr(tool, "target_agent", None)
        
        # Resolve agent ID
        if target_agent_name and target_agent_name in AGENT_NAME_TO_ID:
            agent_id = AGENT_NAME_TO_ID[target_agent_name]
        else:
            agent_id = DEFAULT_AGENT_ID
        
        # Build configuration dict
        config = {
            "tags": getattr(tool, "tags", []),
            "group": getattr(tool, "group", None),
            "icon": getattr(tool, "icon", None),
            "icon_type": getattr(tool, "icon_type", None),
            "icon_color": getattr(tool, "icon_color", None),
            "icon_variant": getattr(tool, "icon_variant", None),
        }
        
        # Get approval config if present
        approval_config = getattr(tool, "approval_config", None)
        if approval_config:
            config["approval_config"] = {
                "enabled": getattr(approval_config, "enabled", False),
                "timeout": getattr(approval_config, "timeout_seconds", 300),
            }
        
        # Get examples if present
        examples = getattr(tool, "examples", None)
        if examples:
            config["examples"] = examples
        
        tool_data.append({
            "name": tool.name,
            "description": tool.description or f"Tool: {tool.name}",
            "agent_id": agent_id,
            "agent_name": target_agent_name,
            "configuration": config,
            "is_system_tool": True,
            "tool_type": _infer_tool_type(tool),
        })
    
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


async def seed_tools() -> dict[str, Any]:
    """
    Main function to discover and seed all system tools.
    """
    from framework.database.connection import get_database
    
    logger.info("Starting system tool seeding...")
    
    # Discover and import tool modules
    modules = discover_tool_modules()
    logger.info(f"Discovered {len(modules)} tool modules")
    
    import_results = import_tool_modules(modules)
    successful_imports = sum(1 for r in import_results.values() if r["status"] == "success")
    failed_imports = sum(1 for r in import_results.values() if r["status"] == "error")
    
    logger.info(f"Successfully imported {successful_imports} modules, {failed_imports} failed")
    
    # Get all registered tools
    tools = get_registered_tools()
    logger.info(f"Found {len(tools)} tools in registry")
    
    if not tools:
        logger.warning("No tools found in registry")
        return {
            "modules_discovered": len(modules),
            "modules_imported": successful_imports,
            "tools_found": 0,
            "tools_seeded": 0,
            "errors": [],
        }
    
    # Connect to database
    db = await get_database()
    if not db:
        raise RuntimeError("Database connection not available. Set DATABASE_URL environment variable.")
    
    results = {
        "modules_discovered": len(modules),
        "modules_imported": successful_imports,
        "tools_found": len(tools),
        "tools_seeded": 0,
        "tools_updated": 0,
        "errors": [],
    }
    
    # Seed each tool
    for tool_data in tools:
        try:
            # Check if tool exists
            existing = await db.get_tool_by_name(tool_data["agent_id"], tool_data["name"])
            
            # Upsert to database
            result = await db.upsert_tool(tool_data)
            
            if existing:
                results["tools_updated"] += 1
                logger.debug(f"✓ Updated tool: {tool_data['name']} → {tool_data['agent_name'] or 'MainAgent'}")
            else:
                results["tools_seeded"] += 1
                logger.debug(f"✓ Created tool: {tool_data['name']} → {tool_data['agent_name'] or 'MainAgent'}")
                
        except Exception as e:
            error_msg = f"Failed to seed {tool_data['name']}: {e}"
            results["errors"].append(error_msg)
            logger.error(f"✗ {error_msg}")
    
    # Summary
    logger.info(f"\n=== Tool Seeding Complete ===")
    logger.info(f"Modules discovered: {results['modules_discovered']}")
    logger.info(f"Modules imported: {results['modules_imported']}")
    logger.info(f"Tools found: {results['tools_found']}")
    logger.info(f"Tools created: {results['tools_seeded']}")
    logger.info(f"Tools updated: {results['tools_updated']}")
    if results["errors"]:
        logger.error(f"Errors: {len(results['errors'])}")
        for err in results["errors"]:
            logger.error(f"  - {err}")
    
    return results


async def main():
    """Entry point for the script."""
    from dotenv import load_dotenv
    load_dotenv()
    
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL environment variable not set")
        logger.info("Set DATABASE_URL to your PostgreSQL connection string")
        sys.exit(1)
    
    try:
        results = await seed_tools()
        
        if results["errors"]:
            sys.exit(1)
            
    except Exception as e:
        logger.error(f"Tool seeding failed: {e}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
