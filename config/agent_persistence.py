"""
Agent ID Persistence Module

This module manages persistent agent IDs to ensure consistency across
application restarts and deployments.
"""

import json
import os
import uuid
from pathlib import Path
from typing import Dict

from framework.logging.enhanced_logger import get_logger

logger = get_logger(__name__)

# Path to the agent IDs configuration file
CONFIG_DIR = Path(__file__).parent
AGENT_IDS_FILE = CONFIG_DIR / "agent_ids.json"

# Default persistent IDs for core agents
DEFAULT_AGENT_IDS = {
    "MasterAgent": "master-agent-001",
}


def load_agent_ids() -> Dict[str, str]:
    """
    Load agent IDs from the configuration file.

    Returns:
        Dictionary mapping agent names to persistent IDs
    """
    try:
        if AGENT_IDS_FILE.exists():
            with open(AGENT_IDS_FILE, "r") as f:
                agent_ids = json.load(f)
                logger.debug(f"Loaded {len(agent_ids)} agent IDs from {AGENT_IDS_FILE}")
                return agent_ids
        else:
            logger.info(f"Agent IDs file not found, creating with defaults: {AGENT_IDS_FILE}")
            save_agent_ids(DEFAULT_AGENT_IDS.copy())
            return DEFAULT_AGENT_IDS.copy()
    except Exception as e:
        logger.error(f"Failed to load agent IDs: {e}")
        return DEFAULT_AGENT_IDS.copy()


def save_agent_ids(agent_ids: Dict[str, str]) -> bool:
    """
    Save agent IDs to the configuration file.

    Args:
        agent_ids: Dictionary mapping agent names to persistent IDs

    Returns:
        True if successful, False otherwise
    """
    try:
        # Ensure config directory exists
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)

        # Write agent IDs to file
        with open(AGENT_IDS_FILE, "w") as f:
            json.dump(agent_ids, f, indent=2, sort_keys=True)

        logger.debug(f"Saved {len(agent_ids)} agent IDs to {AGENT_IDS_FILE}")
        return True
    except Exception as e:
        logger.error(f"Failed to save agent IDs: {e}")
        return False


def get_agent_id(agent_name: str) -> str | None:
    """
    Get the persistent ID for an agent by name.

    Args:
        agent_name: Name of the agent

    Returns:
        Persistent agent ID or None if not found
    """
    agent_ids = load_agent_ids()
    return agent_ids.get(agent_name)


def set_agent_id(agent_name: str, agent_id: str) -> bool:
    """
    Set the persistent ID for an agent.

    Args:
        agent_name: Name of the agent
        agent_id: Persistent ID to assign

    Returns:
        True if successful, False otherwise
    """
    agent_ids = load_agent_ids()
    agent_ids[agent_name] = agent_id
    return save_agent_ids(agent_ids)


def ensure_agent_id(agent_name: str) -> str:
    """
    Ensure an agent has a persistent ID, creating one if necessary.

    Args:
        agent_name: Name of the agent

    Returns:
        Persistent agent ID (existing or newly created)
    """
    # Try to get existing ID
    agent_id = get_agent_id(agent_name)

    if agent_id:
        logger.debug(f"Using existing persistent ID for {agent_name}: {agent_id}")
        return agent_id

    # Generate new ID
    agent_id = str(uuid.uuid4())
    logger.info(f"Generated new persistent ID for {agent_name}: {agent_id}")

    # Save the new ID
    if set_agent_id(agent_name, agent_id):
        return agent_id
    else:
        logger.warning(f"Failed to save persistent ID for {agent_name}, using temporary ID")
        return agent_id


def delete_agent_id(agent_name: str) -> bool:
    """
    Delete the persistent ID for an agent.

    Args:
        agent_name: Name of the agent

    Returns:
        True if successful, False otherwise
    """
    agent_ids = load_agent_ids()
    if agent_name in agent_ids:
        del agent_ids[agent_name]
        return save_agent_ids(agent_ids)
    return False


def list_agent_ids() -> Dict[str, str]:
    """
    List all agent IDs.

    Returns:
        Dictionary mapping agent names to persistent IDs
    """
    return load_agent_ids()


def reset_to_defaults() -> bool:
    """
    Reset agent IDs to default values.

    Returns:
        True if successful, False otherwise
    """
    logger.info("Resetting agent IDs to defaults")
    return save_agent_ids(DEFAULT_AGENT_IDS.copy())


# Export main functions
__all__ = [
    "load_agent_ids",
    "save_agent_ids",
    "get_agent_id",
    "set_agent_id",
    "ensure_agent_id",
    "delete_agent_id",
    "list_agent_ids",
    "reset_to_defaults",
]
