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
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry
from framework.services.in_memory_conversation_store import InMemoryConversationStore

logger = get_logger()

# Track loaded packages to prevent duplicate loading
_loaded_packages: set[str] = set()


async def create_services() -> dict[str, Any]:
    """Create and register core services with support for multiple LLM providers."""

    # Always use LiteLLM service (supports 100+ providers including OpenAI)
    # LiteLLM handles OpenAI and all other providers through unified interface
    logger.info("Initializing LiteLLM service (unified multi-provider support)")
    await _create_litellm_service()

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

    # Create master agent with minimal setup
    master_agent = MasterAgent(name=MASTER_AGENT_NAME)

    logger.debug(f"MasterAgent '{MASTER_AGENT_NAME}' instance created.")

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

    # Advanced caching configuration via environment variables
    enable_response_caching = os.getenv("LITELLM_RESPONSE_CACHING", "true").lower() == "true"
    enable_prompt_caching = os.getenv("LITELLM_PROMPT_CACHING", "true").lower() == "true"
    cache_ttl = int(os.getenv("LITELLM_CACHE_TTL", "3600"))  # 1 hour default
    cache_max_size = int(os.getenv("LITELLM_CACHE_MAX_SIZE", "1000"))

    logger.debug(f"Creating LiteLLM service with model: {default_model}")
    logger.debug(
        f"Caching config: response={enable_response_caching}, prompt={enable_prompt_caching}, TTL={cache_ttl}s, max_size={cache_max_size}"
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




def load_agents_only() -> None:
    """
    Load only agent modules to ensure agents exist before tool registration.
    
    This triggers @agent and @sub_agent decorators, making agents available
    for tools to register with during the subsequent load_tools_only() call.
    """
    logger.info("🤖 Loading agent modules...")
    ensure_package_loaded("agents", recursive=True)
    logger.debug("Agent module loading complete")


def load_tools_only() -> None:
    """
    Load only tool modules after agents are registered.
    
    This triggers @tool decorators, and tools can immediately find their
    target agents since agents were loaded and registered first.
    """
    logger.info("🔧 Loading tool modules...")
    ensure_package_loaded("tools", recursive=True)
    logger.debug("Tool module loading complete")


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


async def _initialize_knowledge_bases(services: dict[str, Any]) -> None:
    """Initialize knowledge bases from configuration."""
    from config.settings import GLOBAL_KNOWLEDGE_BASES
    import asyncio
    
    logger.debug(
        f"GLOBAL_KNOWLEDGE_BASES configured: {len(GLOBAL_KNOWLEDGE_BASES) if GLOBAL_KNOWLEDGE_BASES else 0}"
    )
    
    if not GLOBAL_KNOWLEDGE_BASES or len(GLOBAL_KNOWLEDGE_BASES) == 0:
        logger.debug("No knowledge bases configured, skipping initialization")
        return
        
    from framework.knowledge.knowledge_base import KnowledgeBase
    
    kb_success_count = 0
    kb_failure_count = 0
    
    for i, kb_config in enumerate(GLOBAL_KNOWLEDGE_BASES):
        kb_name = kb_config.get("name", f"unknown_{i}")
        logger.debug(f"Loading KB {i+1}/{len(GLOBAL_KNOWLEDGE_BASES)}: {kb_name}")
        
        try:
            # Check if file paths exist (skip for website/URL sources)
            source_type = kb_config.get("source_type", "file")
            source_paths = kb_config.get("source_paths", [])
            
            if source_type == "file":
                for path in source_paths:
                    if os.path.exists(path):
                        logger.debug(f"File exists: {path}")
                    else:
                        logger.error(f"File missing: {path}")
                        raise FileNotFoundError(f"Knowledge base source file not found: {path}")
            else:
                logger.debug(f"Skipping file existence check for source_type: {source_type}")
            
            logger.debug("Creating KnowledgeBase instance...")
            kb = KnowledgeBase(**kb_config)
            logger.debug(f"KnowledgeBase created: {kb.name} (ID: {kb.id})")
            
            # Increase timeout for KBs with enrichment (can take 10+ minutes for many files)
            if kb_config.get("enable_llm_enrichment", False):
                # Calculate timeout based on content size for enriched KBs
                source_paths = kb_config.get("source_paths", [])
                num_sources = len(source_paths)
                # Estimate ~30 seconds per source file for enrichment processing
                timeout_seconds = max(300.0, num_sources * 30.0)  # Minimum 5 minutes, 30 seconds per file
            else:
                timeout_seconds = 60.0  # Standard timeout for non-enriched KBs
            await asyncio.wait_for(kb.initialize(), timeout=timeout_seconds)
            
            await KnowledgeBase.register(kb)
            logger.info(f"KnowledgeBase {kb.name} registered in global registry")
            
            # Verify registration
            registered_kb = KnowledgeBase.get(kb_name)
            if registered_kb:
                logger.debug(f"Registration verified: {kb_name}")
                kb_success_count += 1
            else:
                logger.error(f"Registration verification failed: {kb_name}")
                kb_failure_count += 1
                
        except asyncio.TimeoutError:
            logger.error(f"TIMEOUT: Knowledge base '{kb_name}' initialization took longer than {timeout_seconds} seconds")
            kb_failure_count += 1
        except Exception as e:
            logger.error(f"Failed to load knowledge base '{kb_name}': {e}", exc_info=True)
            kb_failure_count += 1
    
    logger.info(f"Knowledge base loading completed: {kb_success_count} loaded successfully, {kb_failure_count} failed")




# Optional: Function to switch LLM provider at runtime
async def switch_llm_provider(provider: str, **kwargs):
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
    load_agents_only()
    load_tools_only()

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




async def initialize_app_clean() -> dict[str, Any]:
    """
    Clean startup sequence that eliminates timing issues and redundant loading.
    
    Flow:
    1. Load agents only → All agents exist
    2. Create services and register all agents  
    3. Load tools only → Tools find their target agents immediately
    4. Initialize knowledge bases and warm caches
    
    This eliminates the warnings about tools not finding target agents.
    """
    logger.info("🚀 Starting clean application initialization...")
    
    # Step 1: Load agents first to trigger decorators
    load_agents_only()
    
    # Step 2: Create core services (includes master agent)
    logger.info("🔧 Creating core services...")
    services = await create_services()
    
    # Step 3: Register master agent and process sub-agent auto-registrations  
    from main import AgentRegistry
    from framework.agents.agent import Agent
    agent_registry = AgentRegistry()
    
    master_agent = services.get("master_agent")
    if not master_agent:
        raise RuntimeError("Master agent not created during service initialization")
    
    # Register master agent
    master_agent_id = agent_registry.register(master_agent)
    logger.info(f"Registered master agent '{master_agent.name}' with ID '{master_agent_id}'")
    
    # Process sub-agent auto-registrations
    logger.info("🤖 Processing sub-agent auto-registrations...")
    from framework.registry import process_pending_sub_agent_registrations
    process_pending_sub_agent_registrations(agent_registry)
    
    # Register sub-agents with the registry
    sub_agents = master_agent.get_sub_agents()
    for sub_agent in sub_agents:
        if isinstance(sub_agent, Agent):
            sub_agent_id = agent_registry.register(sub_agent)
            logger.info(f"Registered sub-agent '{sub_agent.name}' with ID '{sub_agent_id}'")
    
    # Step 4: Now load tools - they can find their target agents immediately
    load_tools_only()
    
    # Step 5: Register tools with agents (no more warnings!)
    logger.info("🔧 Registering tools with agents...")
    from framework.registry import global_tool_registry
    
    all_tools = global_tool_registry.list_all_tools()
    logger.info(f"Found {len(all_tools)} tools for registration")
    
    tools_registered = 0
    for tool in all_tools:
        target_agents = global_tool_registry._tool_target_agents.get(tool.name, set())
        
        if not target_agents:
            # Tool available to all agents - register with master agent only
            if not master_agent.tool_manager.has_tool_id(tool.id):
                master_agent.tool_manager.register_tool(tool)
                tools_registered += 1
                logger.debug(f"Registered global tool '{tool.name}' with master agent")
        else:
            # Tool targeted to specific agents
            for agent_name in target_agents:
                target_agent = None
                if agent_name == master_agent.name:
                    target_agent = master_agent
                else:
                    target_agent = agent_registry.get_by_name(agent_name)
                
                if target_agent and not target_agent.tool_manager.has_tool_id(tool.id):
                    target_agent.tool_manager.register_tool(tool)
                    tools_registered += 1
                    logger.debug(f"Registered tool '{tool.name}' with agent '{agent_name}'")
                elif not target_agent:
                    logger.warning(f"Target agent '{agent_name}' not found for tool '{tool.name}'")
    
    logger.info(f"Registered {tools_registered} tool instances with agents")
    
    # Step 6: Initialize knowledge bases and finish setup
    await _initialize_knowledge_bases(services)
    await _warm_agent_caches(services)
    
    # Update config module with instances
    import config.settings as core_config
    core_config.llm_service = services["llm_service"]
    core_config.master_agent = services["master_agent"]
    
    logger.info("✅ Clean application initialization complete!")
    return services


def complete_initialization(
    services: dict[str, Any], agent_registry, skip_sub_agent_registration: bool = False
) -> None:
    """Complete the initialization by processing deferred registrations."""
    # Process deferred registrations, skipping sub-agent registration if already done
    process_deferred_registrations(
        services,
        agent_registry,
        skip_sub_agent_registration=skip_sub_agent_registration,
    )
