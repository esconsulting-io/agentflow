"""
Application startup and service initialization.
"""

import importlib
import os
import pkgutil
from typing import Any

from openai import AsyncOpenAI

# Set tokenizers parallelism before any imports that might use tokenizers
# This prevents the warning about forking after parallelism has been used
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

from agents.master_agent import MasterAgent
from config.settings import MASTER_AGENT_NAME, settings
from framework.llm.llm_service import OpenAICompletionService
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry
from framework.services.in_memory_conversation_store import InMemoryConversationStore

logger = get_logger()

# Track loaded packages to prevent duplicate loading
_loaded_packages: set[str] = set()


async def create_services() -> dict[str, Any]:
    """Create and register core services with support for multiple LLM providers."""

    # Get LLM provider configuration
    llm_provider = os.getenv("LLM_PROVIDER", "openai").lower()
    logger.info(f"Initializing LLM provider: {llm_provider}")

    if llm_provider == "litellm":
        await _create_litellm_service()
    else:
        await _create_openai_service()

    # Register in-memory ConversationStore (swappable for DB later)
    try:
        ServiceRegistry.register("conversation_store", InMemoryConversationStore())
        logger.info("ConversationStore (in-memory) registered in ServiceRegistry.")
    except Exception as e:
        logger.warning(f"Failed to register ConversationStore: {e}")

    # Initialize S3 service if credentials are available
    try:
        from framework.services.s3_service import get_s3_service

        s3_service = get_s3_service()
        ServiceRegistry.register("s3_service", s3_service)
        logger.info("S3Service successfully initialized and registered.")
    except Exception as e:
        logger.warning(f"S3Service not available: {e}. File operations will use local storage only.")
        s3_service = None

    # Create or load master agent from persistence
    master_agent = await create_or_load_master_agent()

    logger.debug(f"MasterAgent '{MASTER_AGENT_NAME}' instance created/loaded.")

    services = {
        "llm_service": ServiceRegistry.get("llm_service"),
        "master_agent": master_agent,
    }

    # Add S3 service if available
    if s3_service:
        services["s3_service"] = s3_service

    return services


def _ensure_restricted_python_default():
    """Ensure sandbox uses RestrictedPython by default for stability."""
    import os as _os

    _os.environ.setdefault("AGENTFLOW_DISABLE_WASM", "true")


async def _create_openai_service():
    """Create and register OpenAI service."""
    if not settings or not settings.OPENAI_API_KEY:
        logger.error("OpenAI API key not configured. Application cannot start LLM services.")
        raise ValueError("OpenAI API key not configured. Please set OPENAI_API_KEY environment variable.")

    logger.debug("Creating OpenAI LLM service.")
    openai_client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
    llm_service = OpenAICompletionService(client=openai_client)

    ServiceRegistry.register("llm_service", llm_service)
    logger.info("OpenAI LLM service registered in ServiceRegistry.")
    _ensure_restricted_python_default()


async def _create_litellm_service():
    """Create and register LiteLLM service with multi-provider support."""
    try:
        from framework.llm.litellm_service import LiteLLMService
    except ImportError as e:
        logger.error("LiteLLM not installed. Run: pip install litellm")
        raise ValueError("LiteLLM not installed. Please install with: pip install litellm") from e

    # Get LiteLLM configuration - default model from config, overrides from environment
    from config.settings import DEFAULT_AGENT_LLM_MODEL

    default_model = DEFAULT_AGENT_LLM_MODEL  # Use config file default (openai/gpt-4o)

    # LiteLLM service configuration
    request_timeout = int(os.getenv("LITELLM_TIMEOUT", "60"))

    # 🚀 NEW: Advanced caching configuration via environment variables
    enable_response_caching = os.getenv("LITELLM_RESPONSE_CACHING", "true").lower() == "true"
    enable_prompt_caching = os.getenv("LITELLM_PROMPT_CACHING", "true").lower() == "true"
    cache_ttl = int(os.getenv("LITELLM_CACHE_TTL", "3600"))  # 1 hour default
    cache_max_size = int(os.getenv("LITELLM_CACHE_MAX_SIZE", "1000"))

    logger.debug(f"Creating LiteLLM service with model: {default_model}")
    logger.debug(
        f"Caching config: response={enable_response_caching}, "
        f"prompt={enable_prompt_caching}, TTL={cache_ttl}s, max_size={cache_max_size}"
    )

    # Validate required API keys for the primary model
    _validate_litellm_api_keys(default_model, [])

    llm_service = LiteLLMService(
        default_model=default_model,
        request_timeout=request_timeout,
        enable_response_caching=enable_response_caching,
        enable_prompt_caching=enable_prompt_caching,
        cache_ttl=cache_ttl,
        cache_max_size=cache_max_size,
    )

    ServiceRegistry.register("llm_service", llm_service)
    logger.info(f"LiteLLM service registered with model: {default_model}")
    _ensure_restricted_python_default()


def _validate_litellm_api_keys(default_model: str, fallback_models: list):
    """Validate that required API keys are set for the configured models."""
    all_models = [default_model] + fallback_models
    required_keys = set()

    for model in all_models:
        provider = model.split("/")[0].lower()

        if provider == "openai":
            required_keys.add(("OPENAI_API_KEY", "OpenAI"))
        elif provider == "anthropic":
            required_keys.add(("ANTHROPIC_API_KEY", "Anthropic"))
        elif provider == "google" or provider == "gemini":
            required_keys.add(("GOOGLE_API_KEY", "Google"))
        elif provider == "vertex_ai":
            required_keys.add(("GOOGLE_APPLICATION_CREDENTIALS", "Google Vertex AI"))
        elif provider == "azure":
            required_keys.add(("AZURE_API_KEY", "Azure OpenAI"))
            required_keys.add(("AZURE_API_BASE", "Azure OpenAI Base URL"))
        elif provider == "bedrock":
            required_keys.add(("AWS_ACCESS_KEY_ID", "AWS Bedrock"))
            required_keys.add(("AWS_SECRET_ACCESS_KEY", "AWS Bedrock"))
        elif provider == "cohere":
            required_keys.add(("COHERE_API_KEY", "Cohere"))
        elif provider == "together":
            required_keys.add(("TOGETHER_API_KEY", "Together AI"))
        elif provider == "groq":
            required_keys.add(("GROQ_API_KEY", "Groq"))
        elif provider == "xai":
            required_keys.add(("XAI_API_KEY", "XAI Grok"))
        elif provider == "ollama":
            # Ollama typically runs locally without API key
            pass

        # Add more providers as needed

    missing_keys = []
    for key, provider_name in required_keys:
        if not os.getenv(key):
            missing_keys.append(f"{key} (for {provider_name})")

    if missing_keys:
        logger.warning(f"Missing API keys for LiteLLM providers: {', '.join(missing_keys)}")
        logger.warning("Some models may not work without proper API keys.")


def load_application_modules() -> None:
    """
    Load all application modules exactly once.

    This is the centralized function for loading all agent and tool modules.
    It ensures automatic discovery while preventing duplicate loading.

    This function should be called at the start of any initialization sequence
    to ensure all decorators are triggered and modules are available.
    """
    logger.info("📦 Loading application modules...")

    # Load agent modules (triggers @agent and @sub_agent decorators)
    ensure_package_loaded("agents", recursive=True)

    # Load tool modules (triggers @tool decorators)
    ensure_package_loaded("tools", recursive=True)

    logger.debug("Application module loading complete")


def ensure_package_loaded(package_name: str, recursive: bool = True) -> None:
    """
    Ensure a package and its submodules are loaded exactly once.

    This preserves the automatic discovery behavior while preventing duplicate loading.
    Developers can add new tool/agent directories and they will be automatically discovered.

    Args:
        package_name: Name of the package to load (e.g., "tools", "agents")
        recursive: Whether to recursively load subpackages
    """
    if package_name in _loaded_packages:
        logger.debug(f"Package '{package_name}' already loaded, skipping to prevent duplicates")
        return

    logger.debug(f"Loading package '{package_name}' for the first time")
    load_modules(package_name, recursive)
    _loaded_packages.add(package_name)


def load_modules(package_name: str, recursive: bool = True) -> None:
    """Load all modules from a package to trigger decorators."""
    try:
        package = importlib.import_module(package_name)
        if not hasattr(package, "__path__"):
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
                count_loaded += 1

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
        logger.error(f"Error loading modules from package {package_name}: {e}", exc_info=True)


async def _reload_agent_tools(services: dict[str, Any]) -> None:
    """Reload tools for agents that may have been created before tools were loaded."""
    try:
        master_agent = services.get("master_agent")
        if master_agent and hasattr(master_agent, "reload_tools_from_registry"):
            new_tools = master_agent.reload_tools_from_registry()
            if new_tools > 0:
                logger.info(f"Reloaded {new_tools} tools for MasterAgent")

        # Also reload tools for any sub-agents
        if master_agent and hasattr(master_agent, "list_sub_agents"):
            # Get sub-agent objects, not just names
            sub_agent_objects = master_agent.get_sub_agents()
            for sub_agent in sub_agent_objects:
                if hasattr(sub_agent, "reload_tools_from_registry"):
                    new_tools = sub_agent.reload_tools_from_registry()
                    if new_tools > 0:
                        logger.info(f"Reloaded {new_tools} tools for sub-agent {sub_agent.name}")

    except Exception as e:
        logger.warning(f"Error reloading agent tools: {e}")


async def _warm_agent_caches(services: dict[str, Any]) -> None:
    """Warm up expensive cached properties to eliminate first-request delays."""
    try:
        master_agent = services.get("master_agent")
        if master_agent:
            logger.info("🔥 Warming agent caches...")

            # Force system prompt cache population
            _ = master_agent.system_prompt
            logger.debug(f"Warmed system prompt cache for {master_agent.name}")

            # Force tool definitions cache population
            _ = master_agent.get_tool_definitions
            logger.debug(f"Warmed tool definitions cache for {master_agent.name}")

            # Warm caches for all sub-agents too
            sub_agent_objects = master_agent.get_sub_agents()
            for sub_agent in sub_agent_objects:
                try:
                    _ = sub_agent.system_prompt
                    _ = sub_agent.get_tool_definitions
                    logger.debug(f"Warmed caches for sub-agent {sub_agent.name}")
                except Exception as e:
                    logger.warning(f"Failed to warm cache for sub-agent {sub_agent.name}: {e}")

            cache_count = 1 + len(sub_agent_objects)  # master + sub-agents
            logger.info(f"✅ Warmed caches for {cache_count} agent(s) - first requests will now be fast!")

    except Exception as e:
        logger.warning(f"Error warming agent caches: {e}")


async def startup_sequence() -> dict[str, Any]:
    """Complete startup sequence for the application."""
    logger.info("🚀 Starting AgentFlow application...")

    # Load all modules to trigger decorators BEFORE creating services
    load_application_modules()

    # Create and register services AFTER modules are loaded
    logger.info("🔧 Creating core services...")
    services = await create_services()

    # Reload tools for agents that may have been created before tools were loaded
    await _reload_agent_tools(services)

    # Warm up agent caches to eliminate first-request delays
    await _warm_agent_caches(services)

    logger.info("✅ AgentFlow startup completed successfully!")
    return services


# Optional: Function to switch LLM provider at runtime
async def switch_llm_provider(provider: str, **kwargs):  # noqa: ARG001
    """Switch LLM provider at runtime (useful for testing)."""
    current_service = ServiceRegistry.get("llm_service", raise_if_missing=False)
    if current_service:
        logger.info(f"Switching from current LLM service to: {provider}")

    if provider.lower() == "openai":
        await _create_openai_service()
    elif provider.lower() == "litellm":
        await _create_litellm_service()
    else:
        raise ValueError(f"Unsupported LLM provider: {provider}")

    logger.info(f"Successfully switched to {provider} LLM service")


def process_deferred_registrations(
    services: dict[str, Any], agent_registry, skip_sub_agent_registration: bool = False
) -> None:
    """
    Process deferred registrations and initialize all agents.

    This function:
    1. Loads all module imports to trigger tool decorators
    2. Registers shared tools with target agents via global registry
    3. Processes sub-agent auto-registrations (if not already done)
    4. Completes agent initialization

    Args:
        services: Services dictionary from initialize_app
        agent_registry: Agent registry for sub-agent registration
        skip_sub_agent_registration: If True, skips sub-agent auto-registration to prevent duplicates
    """
    master_agent = services.get("master_agent")
    if not master_agent:
        logger.error("Master agent not found in services, skipping registration process")
        return

    logger.info("Processing deferred registrations...")

    # === MODULE LOADING ===
    load_application_modules()

    # === SUB-AGENT AUTO-REGISTRATION ===
    # IMPORTANT: Process sub-agent registrations BEFORE tool registration
    # This ensures target agents exist when tools try to register with them
    if not skip_sub_agent_registration:
        logger.info("Processing sub-agent auto-registrations...")
        from framework.registry import process_pending_sub_agent_registrations

        process_pending_sub_agent_registrations(agent_registry)
    else:
        logger.debug("Skipping sub-agent auto-registration (already processed)")

    # === GLOBAL TOOL REGISTRATION ===
    logger.info("Processing global tool registrations...")
    from framework.registry import global_tool_registry

    # Get all tools from global registry
    all_tools = global_tool_registry.list_all_tools()
    logger.info(f"Found {len(all_tools)} unique tools in global registry")

    # Register tools with target agents
    tools_registered = 0
    for tool in all_tools:
        # Get target agents for this tool (empty means available to all agents)
        target_agents = global_tool_registry._tool_target_agents.get(tool.name, set())

        if not target_agents:
            # Tool available to all agents - register with master agent
            try:
                if not master_agent.tool_manager.has_tool_id(tool.id):
                    master_agent.tool_manager.register_tool(tool)
                    tools_registered += 1
                    logger.debug(f"Registered tool '{tool.name}' (ID: {tool.id}) with MasterAgent")
            except Exception as e:
                logger.warning(f"Failed to register tool '{tool.name}' with MasterAgent: {e}")
        else:
            # Tool targeted to specific agents
            for agent_name in target_agents:
                target_agent = None
                if agent_name == MASTER_AGENT_NAME:
                    target_agent = master_agent
                else:
                    target_agent = agent_registry.get_by_name(agent_name)

                if target_agent:
                    try:
                        if not target_agent.tool_manager.has_tool_id(tool.id):
                            target_agent.tool_manager.register_tool(tool)
                            tools_registered += 1
                            logger.debug(f"Registered tool '{tool.name}' (ID: {tool.id}) with agent '{agent_name}'")
                    except Exception as e:
                        logger.warning(f"Failed to register tool '{tool.name}' with agent '{agent_name}': {e}")
                else:
                    logger.warning(f"Target agent '{agent_name}' not found for tool '{tool.name}'")

    logger.info(f"Registered {tools_registered} tool instances with agents")

    # === FINAL STATISTICS ===
    # Log final tool counts for master agent
    tool_count = len(master_agent.tool_manager.list_tools())
    logger.info(f"Master agent '{MASTER_AGENT_NAME}' has {tool_count} tools.")

    # Log final sub-agent counts for master agent
    sub_agent_count = len(master_agent.list_sub_agents())
    logger.info(f"Master agent '{MASTER_AGENT_NAME}' has {sub_agent_count} sub-agents.")

    # Log global registry statistics
    registry_stats = global_tool_registry.get_stats()
    logger.info(f"Global tool registry stats: {registry_stats}")


async def initialize_app() -> dict[str, Any]:
    """Initialize the application with agent persistence support."""
    logger.info("Application startup: Initializing core services and components...")

    # Initialize database-persisted agents first
    await initialize_persisted_agents()

    # Load modules BEFORE creating services to ensure tools are registered
    load_application_modules()

    services = await create_services()

    # Process deferred registrations including sub-agent registration
    from main import AgentRegistry

    agent_registry = AgentRegistry()
    # Register the master agent with the registry
    if services.get("master_agent"):
        agent_registry.register(services["master_agent"])
    process_deferred_registrations(services, agent_registry, skip_sub_agent_registration=False)

    # Reload tools for agents AFTER sub-agents are registered
    await _reload_agent_tools(services)

    # Warm up agent caches to eliminate first-request delays
    await _warm_agent_caches(services)

    # Update config module with instances
    import config.settings as core_config

    # Set the config globals
    core_config.llm_service = services["llm_service"]
    core_config.master_agent = services["master_agent"]

    logger.info("Application initialization complete.")
    return services


def complete_initialization(
    services: dict[str, Any], agent_registry, skip_sub_agent_registration: bool = False
) -> None:
    """Complete the initialization by processing deferred registrations."""
    import asyncio

    # Process deferred registrations, skipping sub-agent registration if already done
    process_deferred_registrations(
        services,
        agent_registry,
        skip_sub_agent_registration=skip_sub_agent_registration,
    )

    # Sync agents to database after tools and sub-agents are registered
    asyncio.create_task(sync_agents_to_database(agent_registry))


async def initialize_persisted_agents() -> None:
    """
    Initialize agents from database persistence and load agent ID cache.

    DATABASE IS REQUIRED - This function will raise an exception if the
    database is not configured or cannot be accessed. The application
    will not start without a properly configured database.

    Raises:
        RuntimeError: If database is not configured or cannot be accessed
    """
    from framework.database.agent_id_cache import load_agent_ids_from_database

    logger.info("🗄️ Initializing persisted agents from database...")

    # Load agent IDs into cache - this is the single source of truth
    # This will raise RuntimeError if DB is not configured
    agent_id_map = await load_agent_ids_from_database()

    if not agent_id_map:
        logger.info("No agents found in database, will create default agents during startup")
    else:
        logger.info(f"✅ Loaded {len(agent_id_map)} agent IDs into cache")
        for name, agent_id in agent_id_map.items():
            logger.debug(f"  - {name}: {agent_id}")


async def create_or_load_master_agent():
    """Create or load the master agent from database persistence."""
    try:
        from framework.services.agent_persistence_service import AgentPersistenceService

        logger.info("🤖 Creating or loading master agent...")

        # Ensure default agent exists in database
        agent_data = await AgentPersistenceService.ensure_default_agent_exists()

        # Create MasterAgent instance (configuration will be loaded from agent_data)
        master_agent = MasterAgent(name=MASTER_AGENT_NAME)

        # Store the database agent_id so the registry can use it
        master_agent._db_agent_id = agent_data.agent_id
        logger.info(f"Master agent will use database ID: {agent_data.agent_id}")

        logger.info(f"✅ Successfully loaded/created master agent: {master_agent.name}")
        return master_agent

    except Exception as e:
        logger.error(f"Error in create_or_load_master_agent: {e}")
        logger.info("Falling back to basic MasterAgent creation")

        # Ultimate fallback
        return MasterAgent(name=MASTER_AGENT_NAME)


async def sync_agents_to_database(agent_registry) -> None:
    """
    Sync all registered agents to the database with current statistics.

    This also updates the agent ID cache to keep it in sync with the database.
    """
    try:
        from framework.database.agent_id_cache import cache_agent_id
        from framework.services.agent_persistence_service import AgentPersistenceService

        logger.info("🔄 Syncing agents to database with updated statistics...")

        # Sync all registered agents
        for agent_id, agent in agent_registry.list_all():
            try:
                await AgentPersistenceService.sync_agent_to_database(agent, agent_id)
                # Update cache to keep it in sync with database
                cache_agent_id(agent.name, agent_id)
            except Exception as sync_error:
                logger.error(f"Failed to sync agent '{agent.name}' to database: {sync_error}")

        logger.info("✅ Agent database synchronization completed")

    except Exception as e:
        logger.error(f"Error during agent database synchronization: {e}")
