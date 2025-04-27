# agent-server/framework/registry.py
import logging
from typing import Dict, List, Any, TYPE_CHECKING

# Avoid circular import for type hint
if TYPE_CHECKING:
    from .base_agent import BaseAgent

logger = logging.getLogger(__name__)

# --- Central Registries ---
# Stores agent instances keyed by their name
agent_registry: Dict[str, 'BaseAgent'] = {}
# Stores tool definitions waiting for their target agent to be available
deferred_registrations: List[Dict[str, Any]] = []

# Define the finalization function
def finalize_tool_registrations(agents_to_register_on: List['BaseAgent']):
    """Iterates deferred registrations and attempts to register tools 
       with the explicitly provided agent instances based on target name."""
    logger.info(f"Finalizing {len(deferred_registrations)} deferred tool registrations...")
    
    # Create a lookup dict from the provided agent instances
    agent_lookup: Dict[str, 'BaseAgent'] = {agent.name: agent for agent in agents_to_register_on}
    logger.debug(f"Agent lookup created for finalization: {list(agent_lookup.keys())}")
    
    registrations_to_process = list(deferred_registrations) # Work on a copy
    deferred_registrations.clear() # Clear original immediately
    
    for reg_info in registrations_to_process:
        target_agent_name = reg_info.get("target_agent_name")
        target_agent = agent_lookup.get(target_agent_name) # Look in the provided agents
        
        if target_agent:
            try:
                logger.debug(f"Registering deferred tool '{reg_info.get('name')}' to agent instance '{target_agent_name}'")
                # Pass only the relevant args to register_tool
                tool_args = {k: v for k, v in reg_info.items() if k != "target_agent_name"}
                target_agent.register_tool(**tool_args)
            except Exception as e:
                logger.error(f"Failed to register deferred tool '{reg_info.get('name')}' to agent '{target_agent_name}': {e}", exc_info=True)
        else:
            logger.warning(f"Agent '{target_agent_name}' was not provided for finalization of tool '{reg_info.get('name')}'. Tool will not be available on any explicitly finalized agent.")
            
    logger.info("Finalization of deferred tool registrations complete.") 