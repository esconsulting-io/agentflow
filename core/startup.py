"""
Application startup and service initialization.
"""
import asyncio
import importlib
import os
import pkgutil
from typing import Dict, Any
from openai import AsyncOpenAI

# Set tokenizers parallelism before any imports that might use tokenizers
# This prevents the warning about forking after parallelism has been used
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

from framework.registry import deferred_tool_registrations, auto_register_sub_agents, discover_and_register_sub_agents
from framework.llm.llm_service import OpenAICompletionService
from framework.services import ServiceRegistry
from framework.models.enums import ExecutionType

from agents.master_agent import MasterAgent

from config.settings import settings, MASTER_AGENT_NAME

from framework.logging.enhanced_logger import get_logger
logger = get_logger()


async def create_services() -> Dict[str, Any]:
    """Create and register core services."""
    if not settings or not settings.OPENAI_API_KEY:
        logger.error("OpenAI API key not configured. Application cannot start LLM services.")
        raise ValueError("OpenAI API key not configured. Please set OPENAI_API_KEY environment variable.")
    
    logger.debug("Creating core services: LLMService.")
    openai_client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
    llm_service = OpenAICompletionService(client=openai_client)
    
    ServiceRegistry.register('llm_service', llm_service)
    logger.debug("Core services registered in ServiceRegistry.")
    
    # Create master agent with minimal setup
    master_agent = MasterAgent(name=MASTER_AGENT_NAME)
    
    logger.debug(f"MasterAgent '{MASTER_AGENT_NAME}' instance created.")
    
    return {
        "llm_service": llm_service,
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


def process_deferred_registrations(services: Dict[str, Any], agent_registry) -> None:
    """Process deferred registrations: tools and sub-agents."""
    from framework.tools.tool import Tool
    
    master_agent = services["master_agent"]
    
    # Collect tools from new decorator system
    def collect_new_tools():
        """Collect tools created by the new @tool decorator."""
        new_tools = []
        
        # Scan for functions with _tool attribute (created by @tool decorator)
        # Need to check sys.modules for all loaded modules since load_modules loads them
        import sys
        modules_to_scan = []
        
        # Add any loaded tool modules
        for module_name in sys.modules.keys():
            if module_name.startswith('tools.') and sys.modules[module_name] is not None:
                modules_to_scan.append(module_name)
        
        for module_name in modules_to_scan:
            try:
                module = __import__(module_name, fromlist=['*'])
                for attr_name in dir(module):
                    attr = getattr(module, attr_name)
                    if hasattr(attr, '_tool') and hasattr(attr, '_target_agent'):
                        new_tools.append({
                            'func': attr,
                            'tool_instance': attr._tool,
                            'target_agent': attr._target_agent
                        })
            except ImportError:
                logger.debug(f"Module {module_name} not found, skipping")
        
        return new_tools
    
    # --- PASS 1: LEGACY TOOL REGISTRATION ---
    if not deferred_tool_registrations:
        logger.info("No deferred tool registrations to process.")
    else:
        logger.info(f"Processing {len(deferred_tool_registrations)} deferred tool registrations...")
        for reg_info in deferred_tool_registrations:
            tool_name = reg_info.get("name")
            if not tool_name:
                logger.warning(f"Tool registration missing name, skipping.")
                continue
                
            # Check for target agent from new system (if function has _target_agent attribute)
            func = reg_info.get("func")
            target_agent_name = MASTER_AGENT_NAME  # Default to master agent
            if func and hasattr(func, '_target_agent') and func._target_agent:
                target_agent_name = func._target_agent
            
            target_agent = None
            if target_agent_name == MASTER_AGENT_NAME:
                target_agent = master_agent
            else:
                target_agent = agent_registry.get_by_name(target_agent_name)

            if not target_agent:
                logger.warning(f"Target agent '{target_agent_name}' not found for tool '{tool_name}'. Skipping.")
                continue
            
            tool_instance = Tool(
                name=tool_name, 
                description=reg_info["description"],
                func=reg_info["func"],
                tags=reg_info.get("tags"),
                group=reg_info.get("group"), 
                examples=reg_info.get("examples"),
                param_descriptions=reg_info.get("param_descriptions"),
            )
            target_agent.register_tool(tool_instance)
            logger.debug(f"Registered tool '{tool_name}' with agent '{target_agent_name}'.")

    # --- PASS 2: SUB-AGENT AUTO-REGISTRATION ---
    logger.info("Processing sub-agent auto-registrations...")
    discover_and_register_sub_agents()
    auto_register_sub_agents(agent_registry)

    # --- PASS 3: NEW TOOL REGISTRATION ---
    new_tools = collect_new_tools()
    if new_tools:
        logger.info(f"Processing {len(new_tools)} tools from new decorator system...")
        for tool_info in new_tools:
            target_agent_name = tool_info['target_agent']
            
            target_agent = None
            if target_agent_name == MASTER_AGENT_NAME:
                target_agent = master_agent
            else:
                target_agent = agent_registry.get_by_name(target_agent_name)
            
            if not target_agent:
                logger.warning(f"Target agent '{target_agent_name}' not found for new tool '{tool_info['tool_instance'].name}'. Skipping.")
                continue
            
            # Check for duplicate tools before registering (using tool ID)
            tool_instance = tool_info['tool_instance']
            if target_agent.tool_manager.has_tool_id(tool_instance.id):
                logger.info(f"Skipping duplicate tool '{tool_instance.name}' (ID: {tool_instance.id}) for agent '{target_agent_name}'")
                continue
            
            target_agent.register_tool(tool_info['tool_instance'])
            logger.info(f"Registered tool '{tool_info['tool_instance'].name}' with agent '{target_agent_name}'")
    
    # Log final tool counts for master agent
    tool_count = len(master_agent.tool_manager.list_tools())
    logger.info(f"Master agent '{MASTER_AGENT_NAME}' has {tool_count} tools.")
    
    # Log final sub-agent counts for master agent
    sub_agent_count = len(master_agent.list_sub_agents())
    logger.info(f"Master agent '{MASTER_AGENT_NAME}' has {sub_agent_count} sub-agents.")

    deferred_tool_registrations.clear()


async def initialize_app() -> Dict[str, Any]:
    """Initialize the application."""
    logger.info("Application startup: Initializing core services and components...")
    
    services = await create_services()
    
    # Update config module with instances
    import config.settings as core_config
    # Set the config globals
    core_config.llm_service = services["llm_service"]
    core_config.master_agent = services["master_agent"]
    
    logger.debug("Loading 'agents', 'tools', and 'tools.internal' packages to trigger decorators...")
    load_modules("agents")
    load_modules("tools")
    load_modules("tools.internal")
    load_modules("tools.salesforce")
    
    logger.info("Application initialization complete.")
    return services


def complete_initialization(services: Dict[str, Any], agent_registry) -> None:
    """Complete the initialization by processing deferred registrations."""
    # Process deferred registrations
    process_deferred_registrations(services, agent_registry)
