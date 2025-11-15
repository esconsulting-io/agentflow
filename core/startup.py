"""
New application startup sequence - database-first architecture.

This module replaces the old startup.py with a simpler, database-driven approach.
Order is CRITICAL: Database → Implementations → Registry → Agents
"""

import os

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
        logger.info("Initializing LiteLLM service...")
        await self._create_litellm_service()
        logger.info("LiteLLM service initialized")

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

    async def _create_litellm_service(self) -> None:
        """Create and register LiteLLM service."""
        try:
            from framework.llm.litellm_service import LiteLLMService
        except ImportError as e:
            raise ValueError("LiteLLM not installed. Please install with: pip install litellm") from e

        from config.settings import DEFAULT_AGENT_LLM_MODEL

        default_model = DEFAULT_AGENT_LLM_MODEL
        request_timeout = int(os.getenv("LITELLM_TIMEOUT", "60"))
        enable_prompt_caching = os.getenv("LITELLM_PROMPT_CACHING", "true").lower() == "true"

        self.llm_service = LiteLLMService(
            default_model=default_model,
            request_timeout=request_timeout,
            enable_prompt_caching=enable_prompt_caching,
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
        
        # Initialize Enrichment service for metadata extraction (PostgreSQL caching)
        try:
            from framework.services.enrichment_service import get_enrichment_service
            
            enrichment_service = get_enrichment_service(
                db=self.db,
                cache_ttl_days=30,
            )
            ServiceRegistry.register("enrichment_service", enrichment_service)
            logger.info("✅ EnrichmentService registered with PostgreSQL caching")
        except Exception as e:
            logger.warning(f"EnrichmentService not available: {e}")
            # Non-critical - enrichment is optional

    async def _load_application_tools(self) -> None:
        """Load application tools (both code-based and database-persisted)."""
        try:
            import importlib
            import pkgutil

            logger.info("🔨 Loading code-based tools...")

            # Load code-based tools from tools/ directory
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

                logger.info(f"✅ Loaded {count} code-based tool modules")

        except Exception as e:
            logger.warning(f"Error loading code-based tools: {e}")
        
        # Load user-created persistent tools from database
        try:
            from framework.services.tool_service import ToolService
            from framework.tools.tool import Tool
            from framework.models.approval_models import ApprovalConfig
            
            logger.info("🔨 Loading user-created tools from database...")
            
            # Get all active user tools
            user_tools = await ToolService.list_tools(include_system=False)
            
            if user_tools:
                logger.info(f"Found {len(user_tools)} user-created tools in database")
                
                # Load each tool and register with its agent
                loaded_count = 0
                for tool_data in user_tools:
                    try:
                        # Get agent
                        agent = await self.registry.get_agent_by_id(tool_data.agent_id, use_cache=False)
                        if not agent:
                            logger.warning(f"Agent {tool_data.agent_id} not found for tool {tool_data.name}, skipping")
                            continue
                        
                        # Create Tool instance from persisted data
                        config = tool_data.configuration or {}
                        approval_cfg = ApprovalConfig(enabled=True) if config.get('require_approval') else None
                        
                        tool = Tool(
                            name=tool_data.name,
                            description=tool_data.description,
                            function_code=tool_data.function_code,
                            tags=config.get('tags', []),
                            group=config.get('group'),
                            icon=config.get('icon'),
                            icon_color=config.get('icon_color'),
                            icon_variant=config.get('icon_variant'),
                            animation_type=config.get('animation_type'),
                            secure_execution=config.get('secure_execution', True),
                            execution_timeout=config.get('execution_timeout'),
                            llm_usage=config.get('llm_usage'),
                            credentials=config.get('credentials'),
                            approval_config=approval_cfg,
                            args_schema=config.get('args_schema'),
                            param_descriptions=config.get('param_descriptions'),
                            examples=config.get('examples'),
                        )
                        
                        # Register tool with agent
                        agent.register_tool(tool)
                        loaded_count += 1
                        
                    except Exception as e:
                        logger.warning(f"Failed to load user tool {tool_data.name}: {e}")
                        continue
                
                logger.info(f"✅ Loaded {loaded_count} user-created tools from database")
            else:
                logger.info("No user-created tools found in database")
                
        except Exception as e:
            logger.warning(f"Error loading user tools from database: {e}")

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
