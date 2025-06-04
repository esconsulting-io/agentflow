# agent-server/framework/registry.py
import logging
from typing import TYPE_CHECKING, Any

# Avoid circular import for type hint
if TYPE_CHECKING:
    from .base_agent import BaseAgent

from .enhanced_logger import get_logger

logger = get_logger()

# --- Central Registries ---
# Stores agent instances keyed by their name
agent_registry: dict[str, "BaseAgent"] = {}
# Stores tool definitions waiting for their target agent to be available
deferred_registrations: list[dict[str, Any]] = []


# Define the finalization function - MAKE SYNC AGAIN
def finalize_tool_registrations(agents_to_register_on: list["BaseAgent"]):
    """Iterates deferred registrations and attempts to register tools
    with the explicitly provided agent instances based on target name.
    """
    logger.info(
        f"Finalizing {len(deferred_registrations)} deferred tool registrations..."
    )

    agent_lookup: dict[str, BaseAgent] = {
        agent.name: agent for agent in agents_to_register_on
    }
    logger.debug(f"Agent lookup created for finalization: {list(agent_lookup.keys())}")

    registrations_to_process = list(deferred_registrations)  # Work on a copy
    deferred_registrations.clear()  # Clear original immediately

    for reg_info in registrations_to_process:
        target_agent_name = reg_info.get("target_agent_name")
        target_agent = agent_lookup.get(target_agent_name)

        if target_agent:
            try:
                tool_args = {
                    k: v for k, v in reg_info.items() if k != "target_agent_name"
                }
                # Call register_tool synchronously
                target_agent.register_tool(**tool_args)
            except Exception as e:
                # Log errors from registration
                logger.error(
                    f"Failed to register deferred tool '{reg_info.get('name')}' to agent '{target_agent_name}': {e}",
                    exc_info=True,
                )
        else:
            logger.warning(
                f"Agent '{target_agent_name}' was not provided for finalization of tool '{reg_info.get('name')}'. Tool will not be available on any explicitly finalized agent."
            )

    logger.info("Finalization of deferred tool registrations complete.")
