# agent-server/framework/registry.py
from typing import TYPE_CHECKING, Any, Dict, List

# Avoid circular import for type hint
if TYPE_CHECKING:
    from .agents.base_agent import BaseAgent

# --- Central Registries ---

# Stores agent instances keyed by their unique name.
# This registry is populated during the startup process.
agent_registry: Dict[str, "BaseAgent"] = {}

# A temporary holding list for agent classes decorated with @register_agent.
# This is the FIRST pass of our two-pass registration.
deferred_agent_registrations: List[Dict[str, Any]] = []

# A temporary holding list for functions decorated with @tool.
# This is the SECOND pass, processed after all agents are in the registry.
deferred_tool_registrations: List[Dict[str, Any]] = []
