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

import asyncio
import importlib
import os
import pkgutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

# Add project root to path for imports
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


# Stable agent IDs from migration 002 - these are the source of truth
# New agents should generate new UUIDs
AGENT_IDS = {
    "MasterAgent": "314c9222-262c-4110-822f-f81e34b7859f",
    "MainAgent": "314c9222-262c-4110-822f-f81e34b7859f",  # Alias
    "MeetingsAgent": "038f1be6-fe25-4fc2-af2b-6c9666705ec1",
    "SalesforceAgent": "7fa82919-7a1f-4a8e-ab07-7ab97498d2ed",
    "SecretAgent": "d7908fea-8020-4832-be39-7e329947662e",
    "WordOfTheDayAgent": "d7908fea-8020-4832-be39-7e329947662e",  # Alias
    "EmailsAgent": "a8f3c521-9d4e-4f2a-b8c7-1e6d5a4b9f3c",
    "TasksAgent": "b9e4d632-0e5f-5g3b-c9d8-2f7e6b5c0g4d",  # New agent
}

# Agent type mappings for AgentFactory
AGENT_TYPE_MAP = {
    "MasterAgent": "master",
    "MainAgent": "master",
    "MeetingsAgent": "meetings",
    "SalesforceAgent": "salesforce",
    "SecretAgent": "secret",
    "WordOfTheDayAgent": "secret",
    "EmailsAgent": "emails",
    "TasksAgent": "tasks",
}

# Default icons for agents without explicit icons
DEFAULT_ICONS = {
    "MasterAgent": "command-line",
    "MainAgent": "command-line",
    "MeetingsAgent": "google_calendar",
    "SalesforceAgent": "salesforce",
    "SecretAgent": "📚",
    "WordOfTheDayAgent": "📚",
    "EmailsAgent": "envelope",
    "TasksAgent": "clipboard-document-list",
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
                    
                # Check for _agent_config attribute (set by @sub_agent decorator)
                config = getattr(obj, "_agent_config", None)
                if config and isinstance(config, dict):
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
    agent_name = config.get("name", cls.__name__)
    
    # Get stable agent ID if exists, otherwise generate new one
    import uuid
    agent_id = AGENT_IDS.get(agent_name) or str(uuid.uuid4())
    
    # Get agent type for factory mapping
    agent_type = AGENT_TYPE_MAP.get(agent_name, config.get("agent_type", "generic"))
    
    # Get icon with fallback
    icon = config.get("icon") or DEFAULT_ICONS.get(agent_name, "cog")
    
    return {
        "agent_id": agent_id,
        "name": agent_name,
        "description": config.get("description", f"System agent: {agent_name}"),
        "icon": icon,
        "icon_type": config.get("icon_type", "heroicon"),
        "agent_type": agent_type,
        "system_prompt": config.get("system_prompt"),
        "custom_instructions": config.get("custom_instructions"),
        "examples": config.get("examples"),
        "is_system_agent": True,
        "implementation_type": "code",
        "is_active": True,
        # Capability flags
        "enable_planning": config.get("enable_planning", False),
        "enable_reasoning": config.get("enable_reasoning", False),
        "enable_reflection": config.get("enable_reflection", False),
        "enable_retrieval": config.get("enable_retrieval", False),
        # Capability configs
        "planning_config": _build_planning_config(config),
        "reasoning_config": _build_reasoning_config(config),
        "reflection_config": _build_reflection_config(config),
        "retrieval_config": config.get("retrieval_config"),
        "knowledge_bases": config.get("knowledge_bases"),
        # LLM config
        "llm_config": _build_llm_config(config),
        # Defaults
        "max_turns": config.get("max_turns", 10),
        "max_reflection_attempts": config.get("max_reflection_attempts", 3),
    }


def _build_planning_config(config: dict[str, Any]) -> dict[str, Any] | None:
    """Build planning config from decorator config."""
    if not config.get("enable_planning"):
        return None
    return {
        "llm_config": config.get("planning_llm_config"),
        "prompt_template": config.get("planning_prompt_template"),
        "max_thought_steps": config.get("planning_max_thought_steps"),
    }


def _build_reasoning_config(config: dict[str, Any]) -> dict[str, Any] | None:
    """Build reasoning config from decorator config."""
    if not config.get("enable_reasoning"):
        return None
    return {
        "llm_config": config.get("reasoning_llm_config"),
        "prompt_template": config.get("reasoning_prompt_template"),
    }


def _build_reflection_config(config: dict[str, Any]) -> dict[str, Any] | None:
    """Build reflection config from decorator config."""
    if not config.get("enable_reflection"):
        return None
    return {
        "llm_config": config.get("reflection_llm_config"),
        "prompt_template": config.get("reflection_prompt_template"),
        "max_attempts": config.get("max_reflection_attempts"),
    }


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


async def seed_agents() -> dict[str, Any]:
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
    for module_name, cls, config in discovered:
        try:
            agent_data = build_agent_data(cls, config)
            agent_name = agent_data["name"]
            
            # Check if agent exists
            existing = await db.get_agent(agent_data["agent_id"])
            
            # Upsert to database
            result = await db.upsert_agent(agent_data)
            
            if existing:
                results["updated"] += 1
                logger.info(f"✓ Updated agent: {agent_name} (ID: {agent_data['agent_id']})")
            else:
                results["seeded"] += 1
                logger.info(f"✓ Created agent: {agent_name} (ID: {agent_data['agent_id']})")
                
        except Exception as e:
            error_msg = f"Failed to seed {cls.__name__}: {e}"
            results["errors"].append(error_msg)
            logger.error(f"✗ {error_msg}")
    
    # Summary
    logger.info(f"\n=== Seeding Complete ===")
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
    
    # Check for DATABASE_URL
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.error("DATABASE_URL environment variable not set")
        logger.info("Set DATABASE_URL to your PostgreSQL connection string")
        sys.exit(1)
    
    try:
        results = await seed_agents()
        
        # Exit with error code if there were failures
        if results["errors"]:
            sys.exit(1)
            
    except Exception as e:
        logger.error(f"Seeding failed: {e}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())

