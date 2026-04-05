"""
New application startup sequence - database-first architecture.

This module replaces the old startup.py with a simpler, database-driven approach.

Startup is split into two phases:
1. Tenant-agnostic: Register agent implementations, create LLM service, load code tools.
   These are global resources identical across all tenants.
2. Tenant-specific (optional pre-warming): If TENANT env var is set, connect to that
   tenant's DB and pre-warm caches. If not set, everything loads lazily per-tenant
   on first request.
"""

import os
from pathlib import Path

from config.settings import MAIN_AGENT_NAME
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
        self._startup_tenant = None  # Track which tenant was used at startup

    async def startup(self) -> None:
        """
        Initialize application in correct order.

        Phase 1 - Tenant-agnostic (always runs):
        1. Register agent implementations (Python code, global)
        2. LLM service creation (global, same API keys)
        3. Load code-based tools (Python imports, global)
        4. Create DatabaseBackedRegistry instance (empty, no DB yet)

        Phase 2 - Tenant-specific (optional pre-warming):
        5. If TENANT env var is set:
           - Connect to DB, health check, pre-warm caches
        6. If TENANT not set:
           - Skip pre-warming, everything loads lazily

        Raises:
            RuntimeError: If startup fails for non-tenant reasons
        """
        if self._initialized:
            logger.warning("Application already initialized, skipping startup")
            return

        logger.info("Starting AgentFlow with database-driven architecture")

        # ===== Phase 1: Tenant-agnostic initialization =====

        # Step 1: Register agent implementations (global, code-based)
        logger.info("Registering agent implementations...")
        from agents import register_agent_implementations

        register_agent_implementations()

        registered = AgentFactory.list_implementations()
        logger.info(f"Registered {len(registered)} agent types: {list(registered.keys())}")

        # Step 2: Create LLM service (global)
        logger.info("Initializing LiteLLM service...")
        await self._create_litellm_service()

        # Step 3: Load code-based tools (global, from decorators)
        logger.info("Loading application tools...")
        await self._load_application_tools()
        logger.info("Application tools loaded")

        # Step 3b: Discover filesystem skills (global)
        logger.info("Discovering agent skills...")
        await self._discover_skills()
        logger.info("Agent skills discovery complete")

        # Step 4: Create registry instance (empty — per-tenant data loads lazily)
        self.registry = DatabaseBackedRegistry(cache_ttl=300, llm_service=self.llm_service)

        # ===== Phase 2: Tenant-specific pre-warming (optional) =====
        # Pre-warming ONLY happens when the TENANT env var is explicitly set.
        # In production, tenant context comes from Auth0 middleware per-request.

        tenant_name = os.getenv("TENANT")

        if tenant_name:
            await self._prewarm_tenant(tenant_name)
        else:
            logger.info(
                "No TENANT configured — skipping pre-warming. "
                "Agents, tools, and KBs will load lazily per-tenant on first request."
            )

        # Step 7: Initialize additional services
        logger.info("Initializing additional services...")
        await self._initialize_services()
        logger.info("Additional services initialized")

        self._initialized = True
        logger.info("AgentFlow startup completed successfully")
        self._log_startup_summary()

    async def _prewarm_tenant(self, tenant_name: str) -> None:
        """Pre-warm caches for a specific tenant. Non-fatal — failures are logged."""
        self._startup_tenant = tenant_name
        logger.info(f"Pre-warming for startup tenant: {tenant_name}")

        try:
            set_current_tenant(tenant_name)

            self.db = await get_database()
            if not self.db:
                logger.error("Failed to connect to database during pre-warming — continuing with lazy loading")
                return

            if not await self.db.health_check():
                logger.error("Database health check failed during pre-warming — continuing with lazy loading")
                return

            logger.info("Database connection established")

            # Auto-sync system agents from decorators BEFORE registry caches them
            await self._sync_system_agents()

            # Pre-warm registry
            await self.registry.initialize()
            agent_count = await self.registry.get_agent_count()
            logger.info(f"Registry initialized with {agent_count} agents")

            # Pre-warm tenant tool state
            try:
                from framework.registry import global_tool_registry

                tenant_state = await global_tool_registry.get_tenant_state()
                assignment_count = sum(len(agents) for agents in tenant_state._tool_target_agents.values())
                user_tool_count = len(tenant_state.list_user_tools())
                logger.info(f"Loaded {assignment_count} tool-agent assignments and {user_tool_count} user tools")
            except (ImportError, RuntimeError, ValueError) as e:
                logger.warning(f"Error pre-warming tenant tool state: {e}")

            # Load main agent
            logger.info("Loading main agent from database...")
            self.main_agent = await self.registry.get_agent_by_name(MAIN_AGENT_NAME)

            if self.main_agent:
                logger.info(f"Main agent loaded: {self.main_agent.name} (ID: {self.main_agent._db_agent_id})")
                tool_count = len(self.main_agent.get_tools())
                logger.debug(f"Main agent loaded with {tool_count} tools")
            else:
                logger.warning("Main agent 'MainAgent' not found during pre-warming — will load lazily")

        except (ImportError, RuntimeError, ValueError, OSError) as e:
            logger.error(f"Pre-warming failed for tenant '{tenant_name}': {e} — continuing with lazy loading")

    async def _create_litellm_service(self) -> None:
        """Create and register LiteLLM service and BatchLLMService."""
        try:
            from framework.llm.batch_service import BatchLLMService
            from framework.llm.litellm_service import LiteLLMService
        except ImportError as e:
            raise ValueError("LiteLLM not installed. Please install with: pip install litellm") from e

        from config.settings import DEFAULT_AGENT_LLM_MODEL

        default_model = DEFAULT_AGENT_LLM_MODEL
        request_timeout = int(os.getenv("LITELLM_TIMEOUT", "60"))

        self.llm_service = LiteLLMService(
            default_model=default_model,
            request_timeout=request_timeout,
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

    async def _load_application_tools(self) -> None:
        """Load code-based application tools (from decorators). Tenant-agnostic."""
        # Only load code-based tools. Tenant-specific tool assignments and
        # user-created tools are loaded lazily via TenantToolState.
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

            # Discover context blocks and entity resolvers.
            from framework.context.discovery import import_context_modules

            ctx_discovery = import_context_modules()
            if ctx_discovery.loaded_count:
                logger.info(f"Loaded {ctx_discovery.loaded_count} context modules")
            if ctx_discovery.failed_count:
                logger.warning(
                    f"Failed to load {ctx_discovery.failed_count} context modules: {ctx_discovery.failed_modules}"
                )

        except (ImportError, RuntimeError, ValueError) as e:
            logger.warning(f"Error loading code-based tools: {e}")

    async def _discover_skills(self) -> None:
        """Discover filesystem skills and populate the global skill registry."""
        try:
            from framework.skills import global_skill_registry

            skill_dirs = [Path(__file__).resolve().parent.parent / "skills"]
            global_skill_registry.discover(skill_dirs)
        except (ImportError, RuntimeError, ValueError) as e:
            logger.warning(f"Error discovering skills: {e}")

    async def _sync_system_agents(self) -> None:
        """
        Auto-sync system agent records and relationships from decorators to DB.

        Makes @agent/@sub_agent decorators the source of truth for system agents.
        Upserts agent records (system_prompt, description, icon, etc.), syncs
        agent_subagents relationships, and updates denormalized counts.

        Runs during pre-warming so code changes take effect on restart without
        manual seed_system_agents.py runs.
        """
        try:
            from framework.agents.sub_agent import SubAgent as SubAgentBase
            from scripts.seed_system_agents import (
                AGENT_IDS,
                AGENT_NAME_ALIASES,
                DEFAULT_ICONS,
                _build_llm_config,
                _sync_agent_counts,
                _sync_agent_relationships,
                discover_agent_classes,
            )

            discovered = discover_agent_classes()
            if not discovered:
                return

            db = self.db

            # Upsert agent records
            agents_synced = 0
            for _module_name, cls, config in discovered:
                raw_name = config.get("name") or cls.__name__
                agent_name = AGENT_NAME_ALIASES.get(raw_name, raw_name)
                agent_id = AGENT_IDS.get(agent_name)
                icon = config.get("icon") or DEFAULT_ICONS.get(agent_name, "cog")
                icon_type = config.get("icon_type", "heroicon")
                if agent_name == "EmailsAgent" and icon == "gmail" and icon_type == "heroicon":
                    icon_type = "custom"

                agent_data = {
                    "name": agent_name,
                    "description": config.get("description", f"System agent: {agent_name}"),
                    "icon": icon,
                    "icon_type": icon_type,
                    "system_prompt": config.get("system_prompt"),
                    "custom_instructions": config.get("custom_instructions"),
                    "implementation_type": "system",
                    "is_active": True,
                    "enable_planning": config.get("enable_planning", False),
                    "enable_reflection": config.get("enable_reflection", False),
                    "enable_retrieval": config.get("enable_retrieval", False),
                    "knowledge_bases": config.get("knowledge_bases"),
                    "llm_config": _build_llm_config(config),
                    "max_turns": config.get("max_turns", 10),
                    "max_reflection_attempts": config.get("max_reflection_attempts", 3),
                }
                if agent_id:
                    agent_data["agent_id"] = agent_id

                existing = await db.get_agent_by_name(agent_name)
                if existing and getattr(existing, "implementation_type", "user") != "system":
                    continue

                await db.upsert_agent(agent_data)
                agents_synced += 1

            # Sync relationships: MainAgent -> sub-agents
            child_names = [
                AGENT_NAME_ALIASES.get(config.get("name") or cls.__name__, config.get("name") or cls.__name__)
                for _, cls, config in discovered
                if issubclass(cls, SubAgentBase)
                and MAIN_AGENT_NAME
                in (getattr(cls, "_sub_agent_registration", {}).get("target_master_agent_names", []))
            ]
            if child_names:
                await _sync_agent_relationships(
                    db=db,
                    parent_agent_name=MAIN_AGENT_NAME,
                    child_agent_names=child_names,
                    dry_run=False,
                    rebuild=False,
                )

                # SubAgent gets the same children as MainAgent (minus itself)
                sub_agent_children = [n for n in child_names if n != "SubAgent"]
                if sub_agent_children:
                    await _sync_agent_relationships(
                        db=db,
                        parent_agent_name="SubAgent",
                        child_agent_names=sub_agent_children,
                        dry_run=False,
                        rebuild=False,
                    )

            # Update denormalized counts
            await _sync_agent_counts(db=db, dry_run=False)

            logger.info(f"Auto-synced {agents_synced} system agents to DB from decorators")
        except (ImportError, RuntimeError, ValueError) as e:
            logger.warning(f"Failed to auto-sync system agents: {e}")

    def _log_startup_summary(self) -> None:
        """Log startup summary information."""
        if self.main_agent:
            tool_count = len(self.main_agent.get_tools())
            logger.debug(
                f"Startup complete: {self.main_agent.name} with {tool_count} tools, {type(self.llm_service).__name__}"
            )
        else:
            logger.debug(f"Startup complete (no pre-warmed tenant): {type(self.llm_service).__name__}")

    async def shutdown(self) -> None:
        """Clean shutdown."""
        if not self._initialized:
            logger.debug("Application not initialized, skipping shutdown")
            return

        logger.info("Shutting down AgentFlow...")

        # Invalidate caches (all tenants)
        if self.registry:
            await self.registry.invalidate_cache(global_invalidation=True)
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
