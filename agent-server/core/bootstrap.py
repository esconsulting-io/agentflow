# agent-server/core/bootstrap.py
import logging
import importlib
import pkgutil
import os
import asyncio

# Import necessary components from framework and registry
from framework.registry import finalize_tool_registrations, agent_registry
# Import master_agent to ensure it's created before agent imports
from .config import master_agent # Import necessary for agent registration

logger = logging.getLogger(__name__)

# Master agent registration remains here as it's created in config
if master_agent:
   agent_registry[master_agent.name] = master_agent
   logger.info(f"Registered master agent '{master_agent.name}' in registry.")
else:
   logger.warning("Master agent is None at bootstrap time, cannot register.")

def load_agents():
    """Dynamically load all agent modules from the agents package.
    This ensures that @agent and @register_agent decorators run.
    """
    try:
        import agents # Import the package
        agents_path = os.path.dirname(agents.__file__)
        logger.info(f"Scanning for agents in: {agents_path}")
        
        # Iterate through modules in the agents directory
        for _, name, _ in pkgutil.iter_modules([agents_path]):
            if name not in ['__init__']: # Skip init
                try:
                    module_name = f'agents.{name}'
                    logger.debug(f"Attempting to import agent module: {module_name}")
                    importlib.import_module(module_name)
                    logger.info(f"Loaded agent module: {module_name}")
                except Exception as e:
                    logger.error(f"Failed to load agent module {module_name}: {e}")
                    
    except ImportError:
        logger.warning("'agents' package not found or error during import.")
    except Exception as e:
        logger.exception("Unexpected error during load_agents execution.")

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

async def initialize_clients():
    """Initialize all registered clients using the client registry."""
    try:
        from framework.client_registry import initialize_all_clients
        logger.info("Initializing registered clients...")
        success = await initialize_all_clients()
        if success:
            logger.info("All clients initialized successfully")
        else:
            logger.warning("Some clients failed to initialize")
        return success
    except ImportError:
        logger.warning("Client registry not found, skipping client initialization")
        return True
    except Exception as e:
        logger.exception(f"Unexpected error during client initialization: {e}")
        return False

async def bootstrap_app_async():
    """Async version of bootstrap process to handle client initialization."""
    # 1. Load Agents dynamically
    logger.info("Loading agents dynamically...")
    load_agents()
    logger.info("Agent loading complete.")

    # 2. Load Tools (populates deferred_registrations)
    logger.info("Loading tools...")
    load_tools()
    logger.info("Tool loading complete.")
    
    # 3. Initialize clients
    logger.info("Initializing clients...")
    await initialize_clients()
    logger.info("Client initialization complete.")
    
    # Return registered agents for finalization by FastAPI startup
    return list(agent_registry.values())

def bootstrap_app():
    """Synchronous bootstrap function that runs the async bootstrap."""
    logger.info("--- Starting Application Bootstrap --- ")
    
    # Create and run the event loop for the async bootstrap
    import asyncio
    
    try:
        # Get or create an event loop
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
        
        # Create a task for the bootstrap process
        global _bootstrap_task
        _bootstrap_task = loop.create_task(bootstrap_app_async())
        
        # Run the task to completion
        agents = loop.run_until_complete(_bootstrap_task)
        
        logger.info("--- Application Bootstrap Complete --- ")
        return agents
    except Exception as e:
        logger.exception(f"Error during bootstrap: {e}")
        raise

# Create a reference to the bootstrap task
_bootstrap_task = None

async def get_registered_agents():
    """Get the list of registered agents, waiting for bootstrap if needed."""
    global _bootstrap_task
    if _bootstrap_task is None:
        return list(agent_registry.values())
    
    if not _bootstrap_task.done():
        logger.info("Waiting for bootstrap task to complete...")
        await _bootstrap_task
    return list(agent_registry.values())

# Execute bootstrap process when this module is imported
bootstrap_app() 