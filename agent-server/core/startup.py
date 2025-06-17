"""
Application startup and initialization.
This replaces the complex bootstrap.py
"""
import importlib
import pkgutil
from typing import Dict, Any
from openai import AsyncOpenAI

from framework.registry import agent_registry, deferred_agent_registrations, deferred_tool_registrations
from framework.llm.llm_service import OpenAICompletionService
from framework.streaming.call_tracker import CallTracker
from framework.services import ServiceRegistry

from agents.master_agent import MasterAgent

from .config import settings, MASTER_AGENT_NAME

from framework.streaming.enhanced_logger import get_logger
logger = get_logger()


async def create_services() -> Dict[str, Any]:
    """Create and register core services."""
    if not settings or not settings.OPENAI_API_KEY:
        logger.error("OpenAI API key not configured. Application cannot start LLM services.")
        raise ValueError("OpenAI API key not configured. Please set OPENAI_API_KEY environment variable.")
    
    logger.debug("Creating core services: LLMService, CallTracker.")
    openai_client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
    llm_service = OpenAICompletionService(client=openai_client)
    call_tracker = CallTracker(max_history=settings.CALL_TRACKER_MAX_HISTORY)
    
    ServiceRegistry.register('llm_service', llm_service)
    ServiceRegistry.register('call_tracker', call_tracker)
    logger.debug("Core services registered in ServiceRegistry.")
    
    # Create master agent with minimal setup
    master_agent = MasterAgent(name=MASTER_AGENT_NAME)
    
    # Register master agent
    agent_registry[MASTER_AGENT_NAME] = master_agent
    
    logger.debug(f"MasterAgent '{MASTER_AGENT_NAME}' instance created and added to agent_registry.")
    
    return {
        "llm_service": llm_service,
        "call_tracker": call_tracker,
        "master_agent": master_agent
    }


def load_modules(package_name: str, recursive: bool = True) -> None:
    """Load all modules from a package to trigger decorators."""
    try:
        package = importlib.import_module(package_name)
        if not hasattr(package, '__path__'):
            logger.debug(f"Skipping {package_name} as it's not a package (no __path__).")
            return
            
        package_path = package.__path__[0]
        logger.debug(f"Loading modules from package: {package_name} (Path: {package_path})")
        
        # Load direct modules
        count_loaded = 0
        for _, name, is_pkg in pkgutil.iter_modules([package_path]):
            if name in ["__init__", "master_agent_definition_module_if_any"]:
                continue
            try:
                full_name = f"{package_name}.{name}"
                importlib.import_module(full_name)
                logger.debug(f"Successfully imported module: {full_name}")
                count_loaded +=1
                
                if is_pkg and recursive:
                    load_modules(full_name, recursive=True)
            except Exception as e:
                logger.warning(f"Failed to load module {package_name}.{name}: {e}", exc_info=False)
        if count_loaded > 0:
            logger.info(f"Loaded {count_loaded} module(s) from {package_name}.")
        else:
            logger.debug(f"No new modules loaded directly from {package_name}.")

    except ImportError:
        logger.warning(f"Package {package_name} not found for module loading.")
    except Exception as e:
        logger.error(f"Error loading package {package_name}: {e}", exc_info=True)


def process_deferred_registrations(services: Dict[str, Any]) -> None:
    """Process deferred registrations in two passes: agents, then tools."""
    from framework.tools.base_tool import BaseTool
    
    # --- PASS 1: AGENT REGISTRATION ---
    if not deferred_agent_registrations:
        logger.info("No deferred agent registrations to process.")
    else:
        logger.info(f"Processing {len(deferred_agent_registrations)} deferred agent registrations...")
        for reg_info in deferred_agent_registrations:
            sub_agent_class = reg_info.get("sub_agent_class")
            agent_config = reg_info.get("agent_config", {})
            agent_name = agent_config.get("name", "UnnamedSubAgent")
            master_agent_name = reg_info.get("target_master_agent_name")
            master_agent = agent_registry.get(master_agent_name)

            if not master_agent:
                logger.error(f"Master agent '{master_agent_name}' not found for sub-agent '{agent_name}'. Skipping.")
                continue

            if agent_name not in agent_registry:
                logger.info(f"Sub-agent '{agent_name}' not in registry, instantiating now.")
                instance = sub_agent_class(name=agent_name)
                agent_registry[agent_name] = instance
    
    # --- PASS 2: TOOL REGISTRATION ---
    if not deferred_tool_registrations:
        logger.info("No deferred tool registrations to process.")
    else:
        logger.info(f"Processing {len(deferred_tool_registrations)} deferred tool registrations...")
        for reg_info in deferred_tool_registrations:
            tool_name = reg_info.get("name")
            target_agent_name = reg_info.get("target_agent_name", MASTER_AGENT_NAME)
            target_agent = agent_registry.get(target_agent_name)

            if not target_agent:
                logger.warning(f"Target agent '{target_agent_name}' not found for tool '{tool_name}'. Skipping.")
                continue
            
            tool_instance = BaseTool(
                func=reg_info["func"], 
                name=tool_name, 
                description=reg_info["description"],
                args_schema=reg_info.get("args_schema"),
                tags=reg_info.get("tags"),
                group=reg_info.get("group"), 
                icon=reg_info.get("icon"),
                callable_type=reg_info.get("callable_type", "tool"),
                param_descriptions=reg_info.get("param_descriptions"),
                max_retries=reg_info.get("max_retries"), 
                retry_strategy=reg_info.get("retry_strategy"),
                retry_delay=reg_info.get("retry_delay"),
                backoff_factor=reg_info.get("backoff_factor"),
                retry_on_exceptions=reg_info.get("retry_on_exceptions"),
                max_retry_time=reg_info.get("max_retry_time"), 
                examples=reg_info.get("examples"),
                inject_context_on_error=reg_info.get("inject_context_on_error"),
            )
            target_agent.register_tool(tool_instance)
            logger.debug(f"Registered tool '{tool_name}' with agent '{target_agent_name}'.")

    # --- PASS 3: TOOL INHERITANCE ---
    logger.info("Starting tool inheritance process...")
    master_agent = agent_registry.get(MASTER_AGENT_NAME)
    if not master_agent:
        logger.error("MasterAgent not found in registry. Cannot perform tool inheritance.")
        return

    for agent_name, agent_instance in agent_registry.items():
        if agent_name == MASTER_AGENT_NAME:
            continue # Skip the master agent itself

        logger.debug(f"Inheriting tools from sub-agent '{agent_name}' to '{MASTER_AGENT_NAME}'.")
        for tool_name, tool_instance in agent_instance.tool_manager.tools.items():
            if master_agent.tool_manager.get_tool(tool_name):
                logger.warning(f"Tool '{tool_name}' from sub-agent '{agent_name}' already exists in MasterAgent. Skipping.")
            else:
                master_agent.register_tool(tool_instance)
                logger.debug(f"Inherited tool '{tool_name}' from '{agent_name}' to MasterAgent.")
    
    # Log final tool count again after inheritance
    final_tool_count = len(master_agent.tool_manager.list_tools())
    logger.info(f"Master agent '{MASTER_AGENT_NAME}' has {final_tool_count} tools after inheritance.")

    deferred_agent_registrations.clear()
    deferred_tool_registrations.clear()


async def initialize_app() -> Dict[str, Any]:
    """Initialize the application."""
    logger.info("Application startup: Initializing core services and components...")
    
    services = await create_services()
    
    # Update config module with instances
    import core.config
    core.config.llm_service = services["llm_service"]
    core.config.call_tracker = services["call_tracker"]
    core.config.master_agent = services["master_agent"]
    
    logger.debug("Loading 'agents', 'tools', and 'framework.tools.internal' packages to trigger decorators...")
    load_modules("agents")
    load_modules("tools")
    load_modules("framework.tools.internal")
    
    # Process deferred registrations
    process_deferred_registrations(services)
    
    logger.info("Application initialization complete.")
    return services
