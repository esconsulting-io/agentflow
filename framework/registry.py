# agent-server/framework/registry.py
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Type
import inspect

# Avoid circular import for type hint
if TYPE_CHECKING:
    from .agents.agent import Agent
    from .agents.sub_agent import SubAgent

# --- Central Registries ---

# Stores agent instances keyed by their unique name.
# This registry is populated during the startup process.
agent_registry: Dict[str, "Agent"] = {}

# A temporary holding list for agent classes decorated with @register_agent.
# This is the FIRST pass of our two-pass registration.
deferred_agent_registrations: List[Dict[str, Any]] = []

# A temporary holding list for functions decorated with @tool.
# This is the SECOND pass, processed after all agents are in the registry.
deferred_tool_registrations: List[Dict[str, Any]] = []

# A temporary holding list for sub-agent classes decorated with @sub_agent.
# These will be auto-registered with their master agents during startup.
deferred_sub_agent_registrations: List[Dict[str, Any]] = []


# --- Auto-Registration Functions ---

def register_sub_agent_for_auto_registration(
    sub_agent_class: Type["SubAgent"],
    master_agent_names: List[str],
    agent_config: Dict[str, Any]
) -> None:
    """
    Register a sub-agent class for auto-registration with master agents.
    
    This is called by the @sub_agent decorator when master_agents is specified.
    The actual registration happens during startup when all agents are available.
    
    Args:
        sub_agent_class: The SubAgent class to register
        master_agent_names: List of master agent names to register with
        agent_config: Configuration for the sub-agent
    """
    deferred_sub_agent_registrations.append({
        "sub_agent_class": sub_agent_class,
        "master_agent_names": master_agent_names,
        "agent_config": agent_config
    })


def auto_register_sub_agents() -> None:
    """
    Auto-register all deferred sub-agents with their master agents.
    
    This should be called after all agents have been instantiated and
    added to the agent_registry.
    """
    from .streaming.enhanced_logger import get_logger
    
    logger = get_logger()
    
    for registration in deferred_sub_agent_registrations:
        sub_agent_class = registration["sub_agent_class"]
        master_agent_names = registration["master_agent_names"]
        agent_config = registration["agent_config"]
        
        sub_agent_name = agent_config.get("name", sub_agent_class.__name__)
        
        for master_agent_name in master_agent_names:
            if master_agent_name in agent_registry:
                master_agent = agent_registry[master_agent_name]
                
                try:
                    # Create sub-agent instance
                    sub_agent_instance = sub_agent_class()
                    
                    # Register with master agent
                    master_agent.register_sub_agent(sub_agent_instance)
                    
                    logger.info(f"Auto-registered sub-agent '{sub_agent_name}' with master agent '{master_agent_name}'")
                    
                except Exception as e:
                    logger.error(f"Failed to auto-register sub-agent '{sub_agent_name}' with master agent '{master_agent_name}': {e}")
            else:
                logger.warning(f"Master agent '{master_agent_name}' not found in registry for sub-agent '{sub_agent_name}'")


def find_sub_agent_classes() -> List[Type["SubAgent"]]:
    """
    Find all SubAgent classes in the current module and imported modules.
    
    This is used to discover sub-agent classes that might not be explicitly
    imported or registered.
    """
    from .agents.sub_agent import SubAgent
    from .decorators.sub_agent import is_sub_agent_class
    
    sub_agent_classes = []
    
    # Check only our application modules in sys.modules to avoid third-party module issues
    import sys
    for module_name, module in sys.modules.items():
        if module is None:
            continue
            
        # Only check modules that are part of our application
        # Skip third-party modules to avoid import issues like werkzeug
        if not (module_name.startswith('agents.') or 
                module_name.startswith('framework.') or
                module_name.startswith('tools.') or
                module_name == 'agents' or
                module_name == 'framework' or
                module_name == 'tools'):
            continue
            
        try:
            # Look for SubAgent classes in the module
            for name, obj in inspect.getmembers(module, inspect.isclass):
                if (issubclass(obj, SubAgent) and 
                    obj != SubAgent and 
                    is_sub_agent_class(obj)):
                    sub_agent_classes.append(obj)
        except Exception as e:
            # Skip modules that cause import errors
            from .streaming.enhanced_logger import get_logger
            logger = get_logger()
            logger.warning(f"Skipping module '{module_name}' during sub-agent discovery: {e}")
            continue
    
    return sub_agent_classes


def discover_and_register_sub_agents() -> None:
    """
    Discover all decorated sub-agent classes and register them for auto-registration.
    
    This is called during startup to find any sub-agent classes that might
    have been missed during the normal import process.
    """
    from .decorators.sub_agent import get_sub_agent_config, get_sub_agent_registration
    
    sub_agent_classes = find_sub_agent_classes()
    
    for sub_agent_class in sub_agent_classes:
        # Check if already registered
        already_registered = any(
            reg["sub_agent_class"] == sub_agent_class 
            for reg in deferred_sub_agent_registrations
        )
        
        if not already_registered:
            config = get_sub_agent_config(sub_agent_class)
            registration = get_sub_agent_registration(sub_agent_class)
            
            if config and registration and registration.get("auto_register"):
                master_agent_names = registration.get("target_master_agent_names", [])
                if master_agent_names:
                    register_sub_agent_for_auto_registration(
                        sub_agent_class, 
                        master_agent_names, 
                        config
                    )
