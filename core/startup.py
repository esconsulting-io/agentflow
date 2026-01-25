"""
New application startup sequence - database-first architecture.

This module replaces the old startup.py with a simpler, database-driven approach.
Order is CRITICAL: Database → Implementations → Registry → Agents
"""

import os

from config.settings import settings
from framework.agents.agent_factory import AgentFactory
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.database.connection import get_database, set_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry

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
        self.main_agent = None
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

        logger.info("Starting AgentFlow with database-driven architecture")

        # Step 1: Database connection (REQUIRED)
        logger.info("Connecting to database...")
        # Go-forward architecture requires tenant-scoped DB selection.
        tenant_name = os.getenv("TENANT")
        if not tenant_name:
            # For local/dev convenience, default tenant DB to whatever DATABASE_URL points at.
            try:
                from urllib.parse import urlparse

                db_url = os.getenv("DATABASE_URL", "")
                parsed = urlparse(db_url)
                tenant_name = (parsed.path or "").lstrip("/") or None
            except Exception:
                tenant_name = None
        if not tenant_name:
            raise RuntimeError(
                "Tenant not configured. Set TENANT (database name) and DATABASE_URL/AURORA_* for database access."
            )
        set_current_tenant(tenant_name)

        self.db = await get_database()
        if not self.db:
            raise RuntimeError("Failed to connect to database. Cannot start application.")

        # Verify database health
        if not await self.db.health_check():
            raise RuntimeError("Database health check failed. Cannot start application.")

        logger.info("Database connection established")

        # Step 2: Register agent implementations
        logger.info("Registering agent implementations...")
        from agents import register_agent_implementations

        register_agent_implementations()

        registered = AgentFactory.list_implementations()
        logger.info(f"Registered {len(registered)} agent types: {list(registered.keys())}")

        # Step 3: Create LLM service
        logger.info("Initializing LiteLLM service...")
        await self._create_litellm_service()

        # Step 4: Initialize registry
        logger.info("Initializing database-backed registry...")
        self.registry = DatabaseBackedRegistry(cache_ttl=300, llm_service=self.llm_service)
        await self.registry.initialize()

        agent_count = await self.registry.get_agent_count()
        logger.info(f"Registry initialized with {agent_count} agents")

        # Step 5: Load tools BEFORE loading agents (tools must be in global registry first)
        logger.info("Loading application tools...")
        await self._load_application_tools()
        logger.info("Application tools loaded")

        # Step 6: Load main agent (now tools are available in global registry)
        logger.info("Loading main agent from database...")
        self.main_agent = await self.registry.get_agent_by_name("MainAgent")

        if not self.main_agent:
            raise RuntimeError(
                "Main agent 'MainAgent' not found in database. "
                "Run migrations to create default agents: python scripts/db_migrate.py"
            )

        logger.info(f"Main agent loaded: {self.main_agent.name} (ID: {self.main_agent._db_agent_id})")

        # Step 7: Initialize additional services
        logger.info("Initializing additional services...")
        await self._initialize_services()
        logger.info("Additional services initialized")

        # Step 8: Verify tools are loaded
        if self.main_agent:
            tool_count = len(self.main_agent.get_tools())
            logger.debug(f"Main agent loaded with {tool_count} tools")

            # No need to invalidate cache on fresh startup - cache is already fresh
            # Cache invalidation is only needed when tools are hot-reloaded during runtime

        self._initialized = True
        logger.info("AgentFlow startup completed successfully")
        self._log_startup_summary()

    async def _create_litellm_service(self) -> None:
        """Create and register LiteLLM service and BatchLLMService."""
        try:
            from framework.llm.litellm_service import LiteLLMService
            from framework.llm.batch_service import BatchLLMService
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
        
        # Register batch service with the LLM service
        batch_service = BatchLLMService(self.llm_service)
        ServiceRegistry.register("batch_service", batch_service)
        logger.debug("BatchLLMService registered")

    async def _initialize_services(self) -> None:
        """Initialize additional services."""
        # Note: S3 service is now tenant-scoped and created on-demand via get_s3_service(tenant)
        # It is no longer registered globally in ServiceRegistry
        
        # Initialize Enrichment service for metadata extraction (PostgreSQL caching)
        try:
            from framework.services.enrichment_service import get_enrichment_service
            
            enrichment_service = get_enrichment_service(
                db=self.db,
                cache_ttl_days=30,
            )
            ServiceRegistry.register("enrichment_service", enrichment_service)
            logger.debug("EnrichmentService registered with PostgreSQL caching")
        except Exception as e:
            logger.warning(f"EnrichmentService not available: {e}")
            # Non-critical - enrichment is optional

    async def _load_application_tools(self) -> None:
        """Load application tools (both code-based and database-persisted)."""
        from framework.registry import global_tool_registry
        
        # Step 1: Load code-based tools (from decorators)
        try:
            logger.info("Loading code-based tools...")

            from framework.tools.discovery import (
                import_internal_capability_modules,
                import_tool_modules,
            )

            # Import core capability tools deterministically first.
            import_internal_capability_modules()

            # Best-effort import of the rest of the tools package.
            discovery = import_tool_modules("tools")
            logger.info(f"Loaded {discovery.loaded_count} code-based tool modules")

        except Exception as e:
            logger.warning(f"Error loading code-based tools: {e}")
        
        # Step 2: Load tool-agent assignments from database (agent_tools table)
        # This populates which tools are available to which agents
        try:
            logger.info("Loading tool-agent assignments from database...")
            assignment_count = await global_tool_registry.load_from_database()
            logger.info(f"Loaded {assignment_count} tool-agent assignments from database")
        except Exception as e:
            logger.warning(f"Error loading tool assignments from database: {e}")
        
        # Step 3: Load user-created persistent tools from database
        try:
            from framework.services.tool_service import ToolService
            from framework.tools.tool import Tool
            from framework.models.approval_models import ApprovalConfig
            
            logger.info("Loading user-created tools from database...")
            
            # Get all active user tools (is_system_tool=False)
            user_tools = await ToolService.list_tools(include_system=False)
            
            if user_tools:
                logger.info(f"Found {len(user_tools)} user-created tools in database")
                
                # Load each tool and register it globally
                loaded_count = 0
                for tool_data in user_tools:
                    try:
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
                            icon_type=config.get('icon_type'),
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
                        
                        # Register tool globally (agent assignments come from agent_tools table)
                        global_tool_registry.register_tool(tool)
                        loaded_count += 1
                        
                    except Exception as e:
                        logger.warning(f"Failed to load user tool {tool_data.name}: {e}")
                        continue
                
                logger.info(f"Loaded {loaded_count} user-created tools from database")
            else:
                logger.info("No user-created tools found in database")
                
        except Exception as e:
            logger.warning(f"Error loading user tools from database: {e}")

    def _log_startup_summary(self) -> None:
        """Log startup summary information."""
        # Concise single-line summary
        tool_count = len(self.main_agent.get_tools())
        logger.debug(f"Startup complete: {self.main_agent.name} with {tool_count} tools, {type(self.llm_service).__name__}")

    async def shutdown(self) -> None:
        """Clean shutdown."""
        if not self._initialized:
            logger.debug("Application not initialized, skipping shutdown")
            return

        logger.info("Shutting down AgentFlow...")

        # Invalidate caches
        if self.registry:
            await self.registry.invalidate_cache()
            logger.debug("Registry cache cleared")

        # Close database
        if self.db:
            await self.db.close()
            logger.debug("Database connection closed")

        self._initialized = False
        logger.info("Shutdown complete")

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
