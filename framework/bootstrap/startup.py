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

import asyncio
from dataclasses import dataclass
import os
import re

from sqlalchemy.exc import SQLAlchemyError

from config.settings import (
    AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED,
    AGENTFLOW_STRICT_DISCOVERY,
    LLM_STREAM_FIRST_CHUNK_TIMEOUT,
    MAIN_AGENT_NAME,
    NON_PRODUCTION_ENVIRONMENTS,
)
from framework.database.connection import get_database, tenant_context
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry

logger = get_logger()


_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}
_TENANT_BOOTSTRAP_DEFERRED_REASON = "tenant bootstrap deferred"
_TENANT_PREWARM_RETRY_MAX_ATTEMPTS = 120


@dataclass(frozen=True)
class StartupTenantReadiness:
    ready: bool
    reason: str | None = None
    agent_count: int | None = None
    main_agent_id: str | None = None

    def as_dict(self) -> dict[str, bool | int | str]:
        payload: dict[str, bool | int | str] = {"ready": self.ready}
        if self.reason is not None:
            payload["reason"] = self.reason
        if self.agent_count is not None:
            payload["agent_count"] = self.agent_count
        if self.main_agent_id is not None:
            payload["main_agent_id"] = self.main_agent_id
        return payload


def _env_flag(name: str) -> bool | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise RuntimeError(f"{name} must be one of: {', '.join(sorted(_TRUE_VALUES | _FALSE_VALUES))}")


def _database_configured() -> bool:
    if os.getenv("DATABASE_URL"):
        return True
    # Use truthiness for all three Aurora pieces so an explicit empty
    # value (``AURORA_PASSWORD=""``) doesn't count as configured — the
    # connection would fail anyway, and the empty-string-is-okay carve-out
    # for AURORA_PASSWORD was just a typo in the original ``is not None``
    # check (easy to misread / mis-extend).
    return bool(os.getenv("AURORA_ENDPOINT") and os.getenv("AURORA_USERNAME") and os.getenv("AURORA_PASSWORD"))


def _allow_start_without_database() -> bool:
    explicit = _env_flag("AGENTFLOW_ALLOW_NO_DATABASE")
    if explicit is not None:
        return explicit
    return os.getenv("ENVIRONMENT", "dev").strip().lower() in NON_PRODUCTION_ENVIRONMENTS


class Application:
    """
    Main application class with proper initialization order.

    This replaces the old scattered initialization functions with a
    single cohesive application class that manages the lifecycle.
    """

    def __init__(self):
        """Initialize application state."""
        self.registry = None
        self.main_agent = None
        self.llm_service = None
        self._initialized = False
        self._startup_tenant_readiness: dict[str, StartupTenantReadiness] = {}
        self._deferred_prewarm_tasks: dict[str, asyncio.Task[None]] = {}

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
            RuntimeError: If startup or configured tenant pre-warming fails
        """
        if self._initialized:
            logger.warning("Application already initialized, skipping startup")
            return

        self._enforce_database_startup_policy()

        # ===== Phase 1: Tenant-agnostic initialization =====

        from framework.extensions import load_configured_extensions

        extension_discovery = load_configured_extensions()
        loaded_extensions = [
            f"{loaded.descriptor.id}@{loaded.descriptor.version}" for loaded in extension_discovery.loaded_extensions
        ]
        logger.info(
            f"Loaded {extension_discovery.loaded_count} AgentFlow extensions",
            data={"extensions": loaded_extensions},
        )

        # ASGI endpoint imports can initialize prompt discovery before the
        # lifespan starts. Refresh descriptor-owned roots now that every
        # configured extension is registered; discovery is idempotent.
        from framework.prompts.blocks import discover_extension_prompts

        discover_extension_prompts()

        # Extension descriptors must be registered before importing agent
        # implementations. Agent imports initialize prompt and artifact
        # discovery, which resolves descriptor-owned content roots.
        from agents import register_agent_implementations
        from framework.agents.agent_factory import AgentFactory
        from framework.agents.database_registry import DatabaseBackedRegistry

        register_agent_implementations()

        registered = AgentFactory.list_implementations()
        logger.info(f"Registered {len(registered)} agent types: {list(registered.keys())}")

        await self._create_litellm_service()
        await self._load_application_tools()

        # Built-in clients register through import-time decorators while tool
        # modules load. Apply explicit extension ownership only after those
        # imports complete so module order cannot silently reclaim a client.
        from framework.extensions.contributions import extension_contribution_registry

        extension_contribution_registry.apply_client_overrides()

        self._validate_composed_registries(registered)

        # Step 3b: Validate every registered content item's agent targeting
        # and emit the one-line startup summary (prompt/artifact/skill counts).
        try:
            from framework.content_validation import validate_and_summarize

            validate_and_summarize(strict=AGENTFLOW_STRICT_DISCOVERY)
        except (ImportError, RuntimeError, ValueError) as e:
            if AGENTFLOW_STRICT_DISCOVERY:
                raise
            logger.warning(f"Content validation failed: {e}")

        # Step 4: Create registry instance (empty — per-tenant data loads lazily)
        self.registry = DatabaseBackedRegistry(llm_service=self.llm_service)

        # ===== Phase 2: Tenant-specific pre-warming (optional) =====
        # Pre-warming happens when PREWARM_TENANTS or TENANT is explicitly set.
        # Auth still chooses tenant context per request, but production can now
        # remove the first-request bootstrap penalty for known tenants.

        tenant_names = self._startup_tenant_names()

        if tenant_names:
            for tenant_name in tenant_names:
                await self._prewarm_tenant(tenant_name)
        else:
            logger.info(
                "No PREWARM_TENANTS or TENANT configured — skipping pre-warming. "
                "Agents, tools, and KBs will load lazily per-tenant on first request."
            )

        deferred_tenants = [
            tenant
            for tenant, readiness in self._startup_tenant_readiness.items()
            if not readiness.ready and readiness.reason == _TENANT_BOOTSTRAP_DEFERRED_REASON
        ]
        unready_tenants = [
            tenant
            for tenant, readiness in self._startup_tenant_readiness.items()
            if not readiness.ready and readiness.reason != _TENANT_BOOTSTRAP_DEFERRED_REASON
        ]
        if unready_tenants:
            details = ", ".join(
                f"{tenant} ({self._startup_tenant_readiness[tenant].reason or 'unknown reason'})"
                for tenant in sorted(unready_tenants)
            )
            raise RuntimeError(f"Startup tenant pre-warming failed: {details}")

        for tenant_name in deferred_tenants:
            self._deferred_prewarm_tasks[tenant_name] = asyncio.create_task(
                self._retry_deferred_tenant_prewarm(tenant_name),
                name=f"tenant-prewarm-retry:{tenant_name}",
            )

        self._initialized = True
        logger.info("AgentFlow startup completed successfully")
        self._log_startup_summary()

    @staticmethod
    def _validate_composed_registries(registered_agents: dict[str, type]) -> None:
        """Validate built-in and customer registrations as one startup composition."""
        from agents.tool_defaults import validate_system_agent_tool_defaults
        from config.settings import AGENTFLOW_STRICT_DISCOVERY
        from framework.artifacts.defaults import load_artifact_defaults
        from framework.extensions.contributions import extension_contribution_registry
        from framework.integrations.manifests import validate_integration_manifest_agent_bindings
        from framework.integrations.probes import validate_integration_probe_bindings
        from framework.registry import tool_registry
        from framework.streaming.artifact_parsers import UI_COMPONENT_TAGS, UNBUFFERED_UI_COMPONENT_TAGS
        from framework.workers.scheduled_job_handlers import get_scheduled_job_specs

        registered_tool_names = {tool.name for tool in tool_registry.list_all_tools()}
        validate_integration_manifest_agent_bindings(registered_agents.keys())
        validate_system_agent_tool_defaults(registered_tool_names)
        extension_contribution_registry.validate_agent_tool_defaults(
            registered_agent_names=registered_agents,
            registered_tool_names=registered_tool_names,
        )
        extension_contribution_registry.validate_agent_relationship_defaults(
            registered_agent_names=registered_agents,
        )
        extension_contribution_registry.validate_new_agent_tool_recommendations(
            registered_tool_names=registered_tool_names,
        )
        artifact_defaults = load_artifact_defaults(strict=AGENTFLOW_STRICT_DISCOVERY)
        from framework.skills.defaults import load_skill_defaults

        extension_contribution_registry.validate_resource_policies(
            agent_names=registered_agents,
            skill_names={default.name for default in load_skill_defaults(strict=AGENTFLOW_STRICT_DISCOVERY)},
            artifact_names={default.name for default in artifact_defaults},
        )
        extension_contribution_registry.validate_agent_artifact_defaults(
            registered_agent_names=registered_agents,
            registered_artifact_names={default.name for default in artifact_defaults},
        )
        extension_contribution_registry.validate_streaming_tags(
            reserved_tags={default.name for default in artifact_defaults}
            | UI_COMPONENT_TAGS
            | UNBUFFERED_UI_COMPONENT_TAGS,
        )
        get_scheduled_job_specs()
        validate_integration_probe_bindings()

    @staticmethod
    def _startup_tenant_names() -> list[str]:
        """Return startup tenants from PREWARM_TENANTS, then TENANT.

        PREWARM_TENANTS accepts comma or whitespace separators so it matches
        TENANT_NAMES and the Docker/Postgres init scripts.
        """
        raw = os.getenv("PREWARM_TENANTS") or os.getenv("TENANT") or ""
        names: list[str] = []
        seen: set[str] = set()
        for part in re.split(r"[\s,]+", raw):
            tenant_name = part.strip()
            if tenant_name and tenant_name not in seen:
                names.append(tenant_name)
                seen.add(tenant_name)
        return names

    @staticmethod
    def _enforce_database_startup_policy() -> None:
        if _database_configured():
            return
        if _allow_start_without_database():
            logger.warning(
                "Starting without database configuration because AGENTFLOW_ALLOW_NO_DATABASE is enabled "
                "or ENVIRONMENT is non-production. Readiness will remain unhealthy until a database is configured."
            )
            return
        raise RuntimeError(
            "Database configuration is required for AgentFlow startup. Set DATABASE_URL or AURORA_ENDPOINT, "
            "AURORA_USERNAME, and AURORA_PASSWORD. For local/docs-only startup, set AGENTFLOW_ALLOW_NO_DATABASE=true."
        )

    def _record_tenant_unready(self, tenant_name: str, reason: str) -> None:
        self._startup_tenant_readiness[tenant_name] = StartupTenantReadiness(ready=False, reason=reason)

    def _record_tenant_ready(self, tenant_name: str, *, agent_count: int, main_agent_id: str) -> None:
        self._startup_tenant_readiness[tenant_name] = StartupTenantReadiness(
            ready=True,
            agent_count=agent_count,
            main_agent_id=main_agent_id,
        )

    def startup_tenant_readiness(self) -> dict[str, dict[str, bool | int | str]]:
        """Return readiness details for tenants explicitly pre-warmed at startup."""
        return {tenant: readiness.as_dict() for tenant, readiness in self._startup_tenant_readiness.items()}

    async def _retry_deferred_tenant_prewarm(self, tenant_name: str) -> None:
        """Retry transient catalog contention until the tenant converges or fails permanently."""
        from framework.bootstrap.tenant_bootstrap import TenantBootstrapDeferred

        try:
            for attempt in range(1, _TENANT_PREWARM_RETRY_MAX_ATTEMPTS + 1):
                await asyncio.sleep(TenantBootstrapDeferred.retry_after_seconds)
                await self._prewarm_tenant(tenant_name)
                readiness = self._startup_tenant_readiness.get(tenant_name)
                if readiness is not None and readiness.ready:
                    return
                logger.warning(
                    f"Startup tenant '{tenant_name}' remains unready after retry {attempt}",
                    event="startup.tenant_prewarm_retry",
                    data={
                        "tenant": tenant_name,
                        "attempt": attempt,
                        "max_attempts": _TENANT_PREWARM_RETRY_MAX_ATTEMPTS,
                        "reason": readiness.reason if readiness is not None else "missing readiness state",
                    },
                )
            logger.error(
                f"Startup tenant '{tenant_name}' exhausted background pre-warm retries",
                event="startup.tenant_prewarm_exhausted",
                data={"tenant": tenant_name, "max_attempts": _TENANT_PREWARM_RETRY_MAX_ATTEMPTS},
            )
        except asyncio.CancelledError:
            raise
        finally:
            current = asyncio.current_task()
            if self._deferred_prewarm_tasks.get(tenant_name) is current:
                self._deferred_prewarm_tasks.pop(tenant_name, None)

    async def _prewarm_tenant(self, tenant_name: str) -> None:
        """Pre-warm caches for a specific tenant and record readiness.

        Uses ``tenant_context`` so the ContextVar is reset before this returns.
        Background tasks spawned later in the lifespan (``_run_expired_cache_cleanup``,
        outbox worker, etc.) inherit the lifespan coroutine's context via
        ``asyncio.create_task(...)``; a leaked tenant here pollutes every
        background loop that asserts a clean baseline between iterations.
        """
        from framework.agents.registry_errors import AgentRegistryUnavailable

        logger.info(f"Pre-warming for startup tenant: {tenant_name}")

        try:
            async with tenant_context(tenant_name):
                tenant_db = await get_database()
                if not tenant_db:
                    self._record_tenant_unready(tenant_name, "database unavailable")
                    logger.error("Failed to connect to database during pre-warming", exc_info=False)
                    return

                if not await tenant_db.health_check():
                    self._record_tenant_unready(tenant_name, "database health check failed")
                    logger.error("Database health check failed during pre-warming", exc_info=False)
                    return

                if AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED:
                    from framework.bootstrap.tenant_bootstrap import bootstrap_tenant

                    bootstrap_result = await bootstrap_tenant(tenant_db)
                    if bootstrap_result.deferred:
                        self.registry._defer_tenant_bootstrap(tenant_name)
                        self._record_tenant_unready(tenant_name, _TENANT_BOOTSTRAP_DEFERRED_REASON)
                        logger.warning(f"Tenant bootstrap deferred for '{tenant_name}'; the next request will retry")
                        return
                    self.registry._bootstrap_deferred_tenants.discard(tenant_name)
                    self.registry._bootstrapped_tenants.add(tenant_name)

                await self.registry.initialize()
                agent_count = await self.registry.get_agent_count()
                logger.info(f"Registry initialized with {agent_count} agents")

                # Pre-warm tenant tool state
                try:
                    from framework.registry import tool_registry

                    tenant_state = await tool_registry.get_tenant_state()
                    assignment_count = tenant_state.active_tool_assignment_count()
                    user_tool_count = len(tenant_state.list_user_tools())
                    logger.info(
                        f"Loaded {assignment_count} active tool-agent assignments and {user_tool_count} user tools"
                    )
                except (ImportError, RuntimeError, ValueError) as e:
                    raise RuntimeError(f"Error pre-warming tenant tool state: {e}") from e

                self.main_agent = await self.registry.get_agent_by_name(MAIN_AGENT_NAME)

                if self.main_agent:
                    logger.info(f"Main agent loaded: {self.main_agent.name} (ID: {self.main_agent._db_agent_id})")
                    tool_count = len(self.main_agent.get_tools())
                    logger.debug(f"Main agent loaded with {tool_count} tools")
                    self._record_tenant_ready(
                        tenant_name,
                        agent_count=agent_count,
                        main_agent_id=self.main_agent._db_agent_id,
                    )
                else:
                    self._record_tenant_unready(tenant_name, "MainAgent not found during pre-warming")
                    logger.warning("Main agent 'MainAgent' not found during pre-warming")

        except (AgentRegistryUnavailable, ImportError, RuntimeError, ValueError, OSError, SQLAlchemyError) as e:
            self._record_tenant_unready(tenant_name, str(e))
            logger.error(f"Pre-warming failed for tenant '{tenant_name}': {e}")

    async def _create_litellm_service(self) -> None:
        """Create and register LiteLLM service and BatchLLMService."""
        try:
            from framework.llm.batch_service import BatchLLMService
            from framework.llm.litellm_service import LiteLLMService
        except ImportError as e:
            raise ValueError("LiteLLM not installed. Sync dependencies with `uv sync --locked`.") from e

        from config.settings import DEFAULT_AGENT_LLM_MODEL

        default_model = DEFAULT_AGENT_LLM_MODEL
        request_timeout = int(os.getenv("LITELLM_TIMEOUT", str(int(LLM_STREAM_FIRST_CHUNK_TIMEOUT))))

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

    async def _load_application_tools(self) -> None:
        """Load code-based application tools (from decorators). Tenant-agnostic."""
        # Only load code-based tools. Tenant-specific tool assignments and
        # user-created tools are loaded lazily via TenantToolState.
        try:
            from framework.tools.discovery import (
                import_internal_tool_modules,
                import_tool_modules,
            )

            # Import core catalog tools deterministically first.
            import_internal_tool_modules(raise_on_failure=AGENTFLOW_STRICT_DISCOVERY)

            # Best-effort import of the rest of the tools package.
            discovery = import_tool_modules("tools", raise_on_failure=AGENTFLOW_STRICT_DISCOVERY)
            logger.info(f"Loaded {discovery.loaded_count} code-based tool modules")
            if discovery.failed_count:
                logger.warning(f"Failed to load {discovery.failed_count} tool modules: {discovery.failed_modules}")

            from framework.toolkits.discovery import import_toolkit_modules

            toolkit_discovery = import_toolkit_modules(raise_on_failure=AGENTFLOW_STRICT_DISCOVERY)
            logger.info(f"Loaded {toolkit_discovery.loaded_count} ToolKit modules")
            if toolkit_discovery.failed_count:
                logger.warning(
                    f"Failed to load {toolkit_discovery.failed_count} ToolKit modules: "
                    f"{toolkit_discovery.failed_modules}"
                )

            from framework.mentions.defaults import load_mention_definitions

            mention_discovery = load_mention_definitions(strict=AGENTFLOW_STRICT_DISCOVERY)
            if mention_discovery.loaded_count:
                logger.info(f"Loaded {mention_discovery.loaded_count} mention content modules")
            if mention_discovery.failed_count:
                if AGENTFLOW_STRICT_DISCOVERY:
                    raise RuntimeError(
                        f"Failed to load {mention_discovery.failed_count} mention content modules: "
                        f"{mention_discovery.failed_modules}"
                    )
                logger.warning(
                    f"Failed to load {mention_discovery.failed_count} mention content modules: "
                    f"{mention_discovery.failed_modules}"
                )

            # Discover context blocks and entity resolvers.
            from framework.context.discovery import import_context_modules

            ctx_discovery = import_context_modules()
            if ctx_discovery.loaded_count:
                logger.info(f"Loaded {ctx_discovery.loaded_count} context modules")
            if ctx_discovery.failed_count:
                if AGENTFLOW_STRICT_DISCOVERY:
                    raise RuntimeError(
                        f"Failed to load {ctx_discovery.failed_count} context modules: {ctx_discovery.failed_modules}"
                    )
                logger.warning(
                    f"Failed to load {ctx_discovery.failed_count} context modules: {ctx_discovery.failed_modules}"
                )

        except (ImportError, RuntimeError, ValueError) as e:
            if AGENTFLOW_STRICT_DISCOVERY:
                raise
            logger.warning(f"Error loading code-based tools: {e}")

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

        deferred_tasks = list(self._deferred_prewarm_tasks.values())
        for task in deferred_tasks:
            task.cancel()
        if deferred_tasks:
            await asyncio.gather(*deferred_tasks, return_exceptions=True)
        self._deferred_prewarm_tasks.clear()

        # Invalidate caches (all tenants)
        if self.registry:
            await self.registry.invalidate_cache(global_invalidation=True)
            logger.debug("Registry cache cleared")

        # Close all tenant database connections
        from framework.database.connection import close_database
        from framework.knowledge.vectordb.pgvector_db import close_shared_pools

        try:
            await close_database()
        finally:
            try:
                await close_shared_pools()
            except Exception:
                # A stuck borrower was already terminated; later shutdown steps must still run.
                logger.warning("Shared vector pools did not drain cleanly; terminated", exc_info=True)
        logger.debug("All database connections closed")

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
