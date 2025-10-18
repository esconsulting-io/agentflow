"""
New application startup sequence - database-first architecture.

This module replaces the old startup.py with a simpler, database-driven approach.
Order is CRITICAL: Database → Implementations → Registry → Agents
"""

import os
from typing import Any

from openai import AsyncOpenAI

# Set tokenizers parallelism before any imports
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

from config.settings import settings
from framework.agents.agent_factory import AgentFactory
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.database.connection import get_database, is_database_configured
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry
from framework.services.postgresql_conversation_store import PostgreSQLConversationStore

logger = get_logger()


class Application:
    """
    Main application class with proper initialization order.

    This replaces the old scattered initialization functions with a
    single cohesive application class that manages the lifecycle.
    """

    def __init__(self):
        """Initialize application state."""
        self.db = None
        self.registry = None
        self.master_agent = None
        self.llm_service = None
        self._initialized = False

    async def startup(self) -> None:
        """
        Initialize application in correct order.

        Order is CRITICAL:
        1. Database connection (REQUIRED)
        2. Agent implementations registration
        3. LLM service creation
        4. Registry initialization
        5. Master agent loading
        6. Additional services

        Raises:
            RuntimeError: If database is not configured or startup fails
        """
        if self._initialized:
            logger.warning("Application already initialized, skipping startup")
            return

        logger.info("🚀 Starting AgentFlow with database-driven architecture")

        # Step 1: Database connection (REQUIRED)
        logger.info("📊 Connecting to database...")
        if not is_database_configured():
            raise RuntimeError(
                "Database not configured. DATABASE_URL environment variable is required. "
                "The new architecture requires a database for agent persistence."
            )

        self.db = await get_database()
        if not self.db:
            raise RuntimeError("Failed to connect to database. Cannot start application.")

        # Verify database health
        if not await self.db.health_check():
            raise RuntimeError("Database health check failed. Cannot start application.")

        logger.info("✅ Database connection established")

        # Step 2: Register agent implementations
        logger.info("📝 Registering agent implementations...")
        from agents import register_agent_implementations

        register_agent_implementations()

        registered = AgentFactory.list_implementations()
        logger.info(f"✅ Registered {len(registered)} agent types: {list(registered.keys())}")

        # Step 3: Create LLM service
        logger.info("🧠 Initializing LLM service...")
        await self._create_llm_service()
        logger.info("✅ LLM service initialized")

        # Step 4: Initialize registry
        logger.info("🗃️ Initializing database-backed registry...")
        self.registry = DatabaseBackedRegistry(cache_ttl=300, llm_service=self.llm_service)
        await self.registry.initialize()

        agent_count = await self.registry.get_agent_count()
        logger.info(f"✅ Registry initialized with {agent_count} agents")

        # Step 5: Load tools BEFORE loading agents (tools must be in global registry first)
        logger.info("🔨 Loading application tools...")
        await self._load_application_tools()
        logger.info("✅ Application tools loaded")

        # Step 6: Load master agent (now tools are available in global registry)
        logger.info("🤖 Loading master agent from database...")
        self.master_agent = await self.registry.get_agent_by_name("MainAgent")

        if not self.master_agent:
            raise RuntimeError(
                "Master agent 'MainAgent' not found in database. "
                "Run migrations to create default agents: python scripts/db_migrate.py"
            )

        logger.info(f"✅ Master agent loaded: {self.master_agent.name} (ID: {self.master_agent._db_agent_id})")

        # Step 7: Initialize additional services
        logger.info("🔧 Initializing additional services...")
        await self._initialize_services()
        logger.info("✅ Additional services initialized")

        # Step 8: Verify tools are loaded and invalidate cache if needed
        logger.info("🔍 Verifying master agent tools...")
        if self.master_agent:
            tool_count = len(self.master_agent.get_tools())
            logger.info(f"✅ Master agent has {tool_count} tools loaded")

            # CRITICAL: Invalidate the registry cache so API requests get fresh agents with tools
            await self.registry.invalidate_cache()
            logger.info("🔄 Invalidated registry cache to ensure fresh agent loads include tools")

        self._initialized = True
        logger.info("✅ AgentFlow startup completed successfully!")
        self._log_startup_summary()

    async def _create_llm_service(self) -> None:
        """Create and register LLM service."""
        llm_provider = os.getenv("LLM_PROVIDER", "openai").lower()

        if llm_provider == "litellm":
            await self._create_litellm_service()
        else:
            await self._create_openai_service()

    async def _create_openai_service(self) -> None:
        """Create and register OpenAI service."""
        from framework.llm.llm_service import OpenAICompletionService

        if not settings or not settings.OPENAI_API_KEY:
            raise ValueError("OpenAI API key not configured. Please set OPENAI_API_KEY environment variable.")

        openai_client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
        self.llm_service = OpenAICompletionService(client=openai_client)

        ServiceRegistry.register("llm_service", self.llm_service)
        logger.debug("OpenAI LLM service registered")

    async def _create_litellm_service(self) -> None:
        """Create and register LiteLLM service."""
        try:
            from framework.llm.litellm_service import LiteLLMService
        except ImportError as e:
            raise ValueError("LiteLLM not installed. Please install with: pip install litellm") from e

        from config.settings import DEFAULT_AGENT_LLM_MODEL

        default_model = DEFAULT_AGENT_LLM_MODEL
        request_timeout = int(os.getenv("LITELLM_TIMEOUT", "60"))
        enable_response_caching = os.getenv("LITELLM_RESPONSE_CACHING", "true").lower() == "true"
        enable_prompt_caching = os.getenv("LITELLM_PROMPT_CACHING", "true").lower() == "true"
        cache_ttl = int(os.getenv("LITELLM_CACHE_TTL", "3600"))
        cache_max_size = int(os.getenv("LITELLM_CACHE_MAX_SIZE", "1000"))

        self.llm_service = LiteLLMService(
            default_model=default_model,
            request_timeout=request_timeout,
            enable_response_caching=enable_response_caching,
            enable_prompt_caching=enable_prompt_caching,
            cache_ttl=cache_ttl,
            cache_max_size=cache_max_size,
        )

        ServiceRegistry.register("llm_service", self.llm_service)
        logger.debug(f"LiteLLM service registered with model: {default_model}")

    async def _initialize_services(self) -> None:
        """Initialize additional services."""
        # Register PostgreSQL-backed conversation store for sub-agent threads
        try:
            ServiceRegistry.register("conversation_store", PostgreSQLConversationStore())
            logger.debug("PostgreSQL ConversationStore registered")
        except Exception as e:
            logger.error(f"Failed to register ConversationStore: {e}")
            raise RuntimeError("ConversationStore is required for sub-agent functionality") from e

        # Initialize S3 service if available
        try:
            from framework.services.s3_service import get_s3_service

            s3_service = get_s3_service()
            ServiceRegistry.register("s3_service", s3_service)
            logger.debug("S3Service registered")
        except Exception as e:
            logger.debug(f"S3Service not available: {e}")

    async def _load_application_tools(self) -> None:
        """Load application tools."""
        try:
            import importlib
            import pkgutil

            logger.info("🔨 Loading application tools...")

            # Load tools package
            tools_package = importlib.import_module("tools")
            if hasattr(tools_package, "__path__"):
                package_path = tools_package.__path__[0]
                count = 0

                for _, name, is_pkg in pkgutil.iter_modules([package_path]):
                    try:
                        full_name = f"tools.{name}"
                        importlib.import_module(full_name)
                        count += 1

                        if is_pkg:
                            # Recursively load submodules
                            sub_package = importlib.import_module(full_name)
                            if hasattr(sub_package, "__path__"):
                                for _, sub_name, _ in pkgutil.iter_modules(sub_package.__path__):
                                    try:
                                        importlib.import_module(f"{full_name}.{sub_name}")
                                        count += 1
                                    except Exception:
                                        pass
                    except Exception as e:
                        logger.debug(f"Could not load tool module {name}: {e}")

                logger.info(f"✅ Loaded {count} tool modules")

        except Exception as e:
            logger.warning(f"Error loading tools: {e}")

    def _log_startup_summary(self) -> None:
        """Log startup summary information."""
        logger.info("=" * 60)
        logger.info("AgentFlow Startup Summary")
        logger.info("=" * 60)
        logger.info("Database: Connected")
        logger.info(f"Registry: Initialized (cache TTL: {self.registry._cache_ttl}s)")
        logger.info(f"Master Agent: {self.master_agent.name}")
        logger.info(f"LLM Service: {type(self.llm_service).__name__}")

        # Log agent statistics
        stats = self.registry.get_cache_stats()
        logger.info(f"Agent Cache: {stats}")

        logger.info("=" * 60)

    async def shutdown(self) -> None:
        """Clean shutdown."""
        if not self._initialized:
            logger.debug("Application not initialized, skipping shutdown")
            return

        logger.info("🛑 Shutting down AgentFlow...")

        # Invalidate caches
        if self.registry:
            await self.registry.invalidate_cache()
            logger.debug("Registry cache cleared")

        # Close database
        if self.db:
            await self.db.close()
            logger.debug("Database connection closed")

        self._initialized = False
        logger.info("👋 Shutdown complete")

    def is_initialized(self) -> bool:
        """Check if application is initialized."""
        return self._initialized

    def get_services(self) -> dict[str, Any]:
        """
        Get services dictionary for backward compatibility.

        Returns:
            Dictionary containing core services
        """
        if not self._initialized:
            raise RuntimeError("Application not initialized. Call startup() first.")

        return {
            "llm_service": self.llm_service,
            "master_agent": self.master_agent,
            "db": self.db,
            "registry": self.registry,
        }


# Global application instance
_app_instance: Application | None = None


async def get_application() -> Application:
    """
    Get the global application instance.

    Returns:
        Application instance

    Raises:
        RuntimeError: If application not initialized
    """
    global _app_instance

    if _app_instance is None:
        _app_instance = Application()

    if not _app_instance.is_initialized():
        await _app_instance.startup()

    return _app_instance


async def initialize_application() -> Application:
    """
    Initialize the application.

    This is the main entry point for application initialization.

    Returns:
        Initialized Application instance
    """
    return await get_application()


# Backward compatibility functions
async def startup_sequence() -> dict[str, Any]:
    """
    Legacy startup sequence for backward compatibility.

    Returns:
        Services dictionary
    """
    app = await get_application()
    return app.get_services()


async def initialize_app() -> dict[str, Any]:
    """
    Legacy initialize_app for backward compatibility.

    Returns:
        Services dictionary
    """
    return await startup_sequence()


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
    """
    Legacy create_services for backward compatibility.

    Returns:
        Services dictionary
    """
    app = await get_application()
    return app.get_services()


def complete_initialization(
    services: dict[str, Any], agent_registry, skip_sub_agent_registration: bool = False
) -> None:
    """
    Legacy complete_initialization for backward compatibility.

    In the new architecture, initialization is handled by the Application class,
    so this function is a no-op.

    Args:
        services: Services dictionary (ignored)
        agent_registry: Agent registry (ignored)
        skip_sub_agent_registration: Whether to skip sub-agent registration (ignored)
    """
    logger.debug("complete_initialization called (no-op in new architecture)")


def process_deferred_registrations(
    services: dict[str, Any], agent_registry, skip_sub_agent_registration: bool = False
) -> None:
    """
    Legacy process_deferred_registrations for backward compatibility.

    In the new architecture, registrations are handled by the Application class,
    so this function is a no-op.

    Args:
        services: Services dictionary (ignored)
        agent_registry: Agent registry (ignored)
        skip_sub_agent_registration: Whether to skip sub-agent registration (ignored)
    """
    logger.debug("process_deferred_registrations called (no-op in new architecture)")
