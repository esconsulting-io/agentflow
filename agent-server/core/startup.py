"""
Application startup and initialization.
This replaces the complex bootstrap.py
"""
import asyncio
import importlib
import pkgutil
from typing import Dict, Any

from framework.enhanced_logger import get_logger
from framework.registry import agent_registry, deferred_registrations
from framework.llm_service import OpenAICompletionService
from framework.call_tracker import CallTracker
from framework.tool_manager import ToolManager
from framework.models import AgentConfig, ReasoningConfig, ReflectionConfig
from framework.services import ServiceRegistry
from agents.master_agent import MasterAgent
from openai import AsyncOpenAI

from .config import settings, MASTER_AGENT_NAME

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
    """Process deferred tool and agent registrations."""
    from framework.base_tool import BaseTool
    
    if not deferred_registrations:
        logger.info("No deferred registrations to process.")
        return
        
    logger.info(f"Processing {len(deferred_registrations)} deferred registrations...")
    
    processed_count = 0
    failed_count = 0

    for reg_info in list(deferred_registrations):
        reg_type = reg_info.get("registration_type")
        target_agent_name = reg_info.get("target_agent_name") or reg_info.get("target_master_agent_name", MASTER_AGENT_NAME)
        item_name = reg_info.get("name", "Unnamed item")
        
        target_agent = agent_registry.get(target_agent_name)

        if not target_agent:
            logger.warning(f"Target agent '{target_agent_name}' not found for {reg_type} '{item_name}'. Skipping.")
            failed_count +=1
            continue
            
        try:
            if reg_type == "standard_tool":
                tool_instance = BaseTool(
                    func=reg_info["func"], 
                    name=reg_info["name"], 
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
                logger.debug(f"Registered tool '{item_name}' with agent '{target_agent_name}'.")
                processed_count += 1
            
            elif reg_type == "sub_agent":
                sub_agent_class = reg_info.get("sub_agent_class")
                decorator_agent_config_dict = reg_info.get("agent_config", {})
                sub_agent_reg_name = decorator_agent_config_dict.get("name", "UnnamedSubAgent")

                if not sub_agent_class:
                    logger.error(f"Sub-agent class missing for '{sub_agent_reg_name}'. Skipping.")
                    failed_count += 1
                    continue

                sub_agent_instance = agent_registry.get(sub_agent_reg_name)
                if not sub_agent_instance:
                    logger.info(f"Sub-agent '{sub_agent_reg_name}' not in registry, instantiating now.")
                    sub_agent_instance = sub_agent_class(name=sub_agent_reg_name)
                    agent_registry[sub_agent_reg_name] = sub_agent_instance
                
                # Get schema and wrapper factory from class
                schema_model = getattr(sub_agent_class, "_sub_agent_tool_schema_def", None)
                wrapper_factory = getattr(sub_agent_class, "_sub_agent_tool_wrapper_factory", None)

                if not schema_model or not wrapper_factory:
                    logger.error(f"Sub-agent '{sub_agent_reg_name}' missing schema or wrapper factory. Skipping tool registration for it.")
                    failed_count += 1
                    continue
                
                tool_wrapper = wrapper_factory(sub_agent_instance, target_agent)
                
                tool_instance = BaseTool(
                    func=tool_wrapper, name=sub_agent_reg_name,
                    description=decorator_agent_config_dict.get("description", f"A specialized sub-agent: {sub_agent_reg_name}"),
                    args_schema=schema_model, callable_type="sub_agent",
                    icon=decorator_agent_config_dict.get("icon"), examples=decorator_agent_config_dict.get("examples"),
                    max_retries=0,
                )
                target_agent.register_tool(tool_instance)
                logger.debug(f"Registered sub-agent '{sub_agent_reg_name}' as tool with agent '{target_agent_name}'.")
                processed_count += 1
            else:
                logger.warning(f"Unknown registration type '{reg_type}' for item '{item_name}'. Skipping.")
                failed_count +=1
                
        except Exception as e:
            logger.error(f"Failed to process registration for {reg_type} '{item_name}': {e}", exc_info=True)
            failed_count +=1
            
    logger.info(f"Deferred registration processing complete. Processed: {processed_count}, Failed/Skipped: {failed_count}.")
    
    # Log final tool count
    master_agent = agent_registry.get(MASTER_AGENT_NAME)
    if master_agent:
        tool_count = len(master_agent.tool_manager.list_tools())
        logger.info(f"Master agent '{MASTER_AGENT_NAME}' has {tool_count} tools after all registrations.")
    
    deferred_registrations.clear()


async def initialize_app() -> Dict[str, Any]:
    """Initialize the application."""
    logger.info("Application startup: Initializing core services and components...")
    
    services = await create_services()
    
    # Update config module with instances
    import core.config
    core.config.llm_service = services["llm_service"]
    core.config.call_tracker = services["call_tracker"]
    core.config.master_agent = services["master_agent"]
    
    logger.debug("Loading 'agents' and 'tools' packages to trigger decorators...")
    load_modules("agents")
    load_modules("tools")
    
    # Process deferred registrations
    process_deferred_registrations(services)
    
    logger.info("Application initialization complete.")
    return services
