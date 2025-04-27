# agent-server/core/bootstrap.py
import logging
import importlib
import pkgutil
import os

# Import necessary components from framework and registry
from framework.registry import finalize_tool_registrations, agent_registry
# Import master_agent to ensure it's created before agent imports
from .config import master_agent 

logger = logging.getLogger(__name__)

# Register the master agent
agent_registry[master_agent.name] = master_agent
logger.info(f"Registered master agent '{master_agent.name}' in registry.")

def bootstrap_app():
    """Loads agents, loads tools, and finalizes registrations."""
    logger.info("--- Starting Application Bootstrap --- ")
    
    # 1. Load Agents (ensures they register themselves)
    logger.info("Loading agents...")
    try:
        # Importing the module executes the code, including @register_agent
        from agents import salesforce_agent 
        logger.info("Successfully imported and registered sub-agents (like SalesforceAgent).")
    except ImportError as e:
         logger.warning(f"Could not import sub-agents: {e}", exc_info=True)
    except Exception as e:
         logger.error(f"Error during sub-agent registration: {e}", exc_info=True)
    logger.info("Agent loading complete.")

    # 2. Load Tools (populates deferred_registrations)
    logger.info("Loading tools...")
    load_tools()
    logger.info("Tool loading complete.")

    # 3. Finalize Registrations - REMOVED FROM HERE, MOVED TO FastAPI STARTUP
    # logger.info("Performing final tool registration...")
    # agents_to_finalize = list(agent_registry.values())
    # logger.info(f"Finalizing tools for agents: {[agent.name for agent in agents_to_finalize]}")
    # finalize_tool_registrations(agents_to_finalize)
    # logger.info("Final tool registration complete.")
    
    logger.info("--- Application Bootstrap Complete (Finalization moved to FastAPI startup) --- ")

# Define load_tools function locally within this bootstrap module
def load_tools():
    """Dynamically load all tool modules from the tools package and its subdirectories.
    This ensures that @tool decorators run and register tools with the agent instances.
    """
    try:
        import tools
        tools_path = os.path.dirname(tools.__file__)
        logger.info(f"Scanning for tools in: {tools_path}")
        
        # Load modules from the main tools directory
        for _, name, _ in pkgutil.iter_modules([tools_path]):
            if name not in ['mcp', '__init__']:  # Skip mcp and __init__
                try:
                    module_name = f'tools.{name}'
                    logger.debug(f"Attempting to import module: {module_name}")
                    importlib.import_module(module_name)
                    logger.info(f"Loaded tool module: {module_name}")
                except Exception as e:
                    logger.error(f"Failed to load tool module {module_name}: {e}", exc_info=True)
        
        # Load modules from subdirectories
        for item in os.listdir(tools_path):
            subdir_path = os.path.join(tools_path, item)
            if os.path.isdir(subdir_path) and not item.startswith('__'):
                init_path = os.path.join(subdir_path, '__init__.py')
                if os.path.exists(init_path):
                    try:
                        package_name = f'tools.{item}'
                        logger.debug(f"Attempting to import package: {package_name}")
                        importlib.import_module(package_name) # Import the package itself first
                        logger.info(f"Loaded tool package: {package_name}")
                        
                        for _, name, _ in pkgutil.iter_modules([subdir_path]):
                            if name not in ['__init__', 'client_singleton']: # Avoid re-importing __init__ or singleton
                                try:
                                    module_name = f'tools.{item}.{name}'
                                    logger.debug(f"Attempting to import sub-module: {module_name}")
                                    importlib.import_module(module_name)
                                    logger.info(f"Loaded tool sub-module: {module_name}")
                                except Exception as e:
                                    logger.error(f"Failed to load tool sub-module {module_name}: {e}", exc_info=True)
                    except Exception as e:
                        logger.error(f"Failed to load tool package {package_name}: {e}", exc_info=True)
    except ImportError:
        logger.warning("'tools' package not found or error during import.")
    except Exception as e:
        logger.exception("Unexpected error during load_tools execution.")

# Execute bootstrap process when this module is imported
bootstrap_app() 