"""
Application startup.

Startup runs in two phases:
1. Tenant-agnostic: load extensions, register agent implementations, create the
   LLM service, and import code-defined tools, toolkits, mentions and entity
   resolvers. These are global resources identical across all tenants.
2. Tenant-specific (optional pre-warming): for each tenant named by
   PREWARM_TENANTS (or TENANT), connect to its database and pre-warm caches.
   With neither set, everything loads lazily per tenant on first request.
"""

import asyncio
from dataclasses import asdict, dataclass
import re
from typing import Literal

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.agent_registry_errors import AgentRegistryUnavailable
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.bootstrap.composition import validate_composition
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import TenantBootstrapDeferred, TenantBootstrapError
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.config import environment as envvars
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.config.settings import AGENTFLOW_ALLOW_NO_DATABASE, AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED
from agentflow_core.content_validation import log_content_summary
from agentflow_core.context.discovery import import_context_modules
from agentflow_core.context.entity_resolvers import register_entity_resolver
from agentflow_core.database.connection import close_database, get_database, probe_database, tenant_context
from agentflow_core.database_endpoint import validate_tenant_name
from agentflow_core.extensions.contributions import extension_contribution_registry
from agentflow_core.extensions.loader import ExtensionLoadResult, load_configured_extensions
from agentflow_core.llm.batch_service import BatchLLMService
from agentflow_core.llm.litellm_service import get_llm_service
from agentflow_core.mcp.oauth_config import explicit_mcp_oauth_configuration, validate_mcp_oauth_configuration
from agentflow_core.mentions.defaults import load_mention_definitions
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.prompts.blocks import discover_extension_prompts
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.slack.events import SLACK_THREAD_REF_SYSTEM
from agentflow_core.slack.thread_context import resolve_slack_thread_entities
from agentflow_core.tools.discovery import import_tool_modules
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.service_registry import ServiceRegistry

logger = get_logger()


TENANT_PREWARM_RETRY_MAX_ATTEMPTS = 120


@dataclass(frozen=True)
class StartupTenantReadiness:
    status: Literal["ready", "deferred", "failed"]
    reason: str | None = None
    agent_count: int | None = None
    main_agent_id: str | None = None

    @property
    def ready(self) -> bool:
        return self.status == "ready"

    def as_dict(self) -> dict[str, bool | int | str]:
        """Readiness payload: ``ready`` plus every field that is set."""
        fields = {name: value for name, value in asdict(self).items() if value is not None}
        return {"ready": self.ready, **fields}


def database_configured() -> bool:
    """True when DATABASE_URL, or every Aurora connection piece, is set to a non-empty value."""
    if envvars.DATABASE_URL.get():
        return True
    return bool(envvars.AURORA_ENDPOINT.get() and envvars.AURORA_USERNAME.get() and envvars.AURORA_PASSWORD.get())


class Application:
    """Process-wide AgentFlow application: startup order, tenant pre-warm readiness, and shutdown."""

    def __init__(self):
        """Initialize application state."""
        self.registry = None
        self.llm_service = None
        self._initialized = False
        self._startup_tenant_readiness: dict[str, StartupTenantReadiness] = {}
        self._deferred_prewarm_tasks: dict[str, asyncio.Task[None]] = {}

    async def startup(self) -> None:
        """
        Initialize application in correct order.

        Phase 1 - Tenant-agnostic (always runs):
        1. Load configured extensions and refresh their prompt roots
        2. Register agent implementations (Python code, global)
        3. Create the LLM service (global, same API keys)
        4. Import code-defined tools, toolkits, mentions and entity resolvers
        5. Validate the composed registries
        6. Create the DatabaseBackedRegistry instance (empty, no DB yet)

        Phase 2 - Tenant-specific (optional pre-warming):
        7. For each tenant in PREWARM_TENANTS, or else TENANT:
           - Connect to its DB, health check, bootstrap, pre-warm caches
        8. With neither set:
           - Skip pre-warming, everything loads lazily

        Raises:
            RuntimeError: If startup or configured tenant pre-warming fails
        """
        if self._initialized:
            logger.warning("Application already initialized, skipping startup", event="startup.already_initialized")
            return

        self._enforce_database_startup_policy()
        if not AGENTFLOW_ALLOW_NO_DATABASE and explicit_mcp_oauth_configuration():
            validate_mcp_oauth_configuration(tenant_id="configuration-check")

        # ===== Phase 1: Tenant-agnostic initialization =====

        extension_discovery = self.load_composition(create_services=True)
        log_content_summary()
        for summary, has_unused in extension_discovery.summaries():
            log = logger.warning if has_unused else logger.info
            log(summary, event="extension.summary")

        # Per-tenant data loads lazily into the registry.
        self.registry = DatabaseBackedRegistry(llm_service=self.llm_service)

        # ===== Phase 2: Tenant-specific pre-warming (optional) =====
        # Pre-warming happens when PREWARM_TENANTS or TENANT is explicitly set.
        # Auth still chooses tenant context per request; pre-warming removes the
        # first-request bootstrap penalty for known tenants.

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
            tenant for tenant, readiness in self._startup_tenant_readiness.items() if readiness.status == "deferred"
        ]
        failed_tenants = [
            tenant for tenant, readiness in self._startup_tenant_readiness.items() if readiness.status == "failed"
        ]
        if failed_tenants:
            details = ", ".join(
                f"{tenant} ({self._startup_tenant_readiness[tenant].reason})" for tenant in sorted(failed_tenants)
            )
            raise RuntimeError(f"Startup tenant pre-warming failed: {details}")

        for tenant_name in deferred_tenants:
            self._deferred_prewarm_tasks[tenant_name] = asyncio.create_task(
                self._retry_deferred_tenant_prewarm(tenant_name),
                name=f"tenant-prewarm-retry:{tenant_name}",
            )

        self._initialized = True
        logger.info("AgentFlow startup completed successfully")

    @staticmethod
    def _startup_tenant_names() -> list[str]:
        """Return startup tenants from PREWARM_TENANTS, then TENANT.

        PREWARM_TENANTS accepts comma or whitespace separators so it matches
        TENANT_NAMES and the Docker/Postgres init scripts.
        """
        setting = envvars.PREWARM_TENANTS if envvars.PREWARM_TENANTS.get() else envvars.TENANT
        raw = setting.get("")
        names: list[str] = []
        seen: set[str] = set()
        for part in re.split(r"[\s,]+", raw):
            tenant_name = part.strip()
            if tenant_name and tenant_name not in seen:
                try:
                    validate_tenant_name(tenant_name)
                except ValueError as exc:
                    raise RuntimeError(f"{setting.name} must hold valid tenant names: {exc}") from None
                names.append(tenant_name)
                seen.add(tenant_name)
        return names

    @staticmethod
    def _enforce_database_startup_policy() -> None:
        if database_configured():
            return
        if AGENTFLOW_ALLOW_NO_DATABASE:
            logger.warning(
                "Starting without database configuration because AGENTFLOW_ALLOW_NO_DATABASE is enabled. "
                "Readiness will remain unhealthy until a database is configured.",
                event="startup.database.disabled",
            )
            return
        raise RuntimeError(
            "Database configuration is required for AgentFlow startup. Set DATABASE_URL or AURORA_ENDPOINT, "
            "AURORA_USERNAME, and AURORA_PASSWORD. For local/docs-only startup, set AGENTFLOW_ALLOW_NO_DATABASE=true."
        )

    def _record_tenant_failed(self, tenant_name: str, reason: str) -> None:
        self._startup_tenant_readiness[tenant_name] = StartupTenantReadiness(status="failed", reason=reason)

    def _record_tenant_deferred(self, tenant_name: str) -> None:
        self._startup_tenant_readiness[tenant_name] = StartupTenantReadiness(
            status="deferred", reason="tenant bootstrap deferred"
        )

    def _record_tenant_ready(self, tenant_name: str, *, agent_count: int, main_agent_id: str | None) -> None:
        self._startup_tenant_readiness[tenant_name] = StartupTenantReadiness(
            status="ready",
            agent_count=agent_count,
            main_agent_id=main_agent_id,
        )

    def startup_tenant_readiness(self) -> dict[str, dict[str, bool | int | str]]:
        """Return readiness details for tenants explicitly pre-warmed at startup."""
        return {tenant: readiness.as_dict() for tenant, readiness in self._startup_tenant_readiness.items()}

    async def _retry_deferred_tenant_prewarm(self, tenant_name: str) -> None:
        """Retry transient catalog contention until the tenant converges or fails permanently."""
        try:
            for attempt in range(1, TENANT_PREWARM_RETRY_MAX_ATTEMPTS + 1):
                await asyncio.sleep(TenantBootstrapDeferred.retry_after_seconds)
                await self._prewarm_tenant(tenant_name)
                readiness = self._startup_tenant_readiness[tenant_name]
                if readiness.ready:
                    return
                logger.warning(
                    f"Startup tenant '{tenant_name}' remains unready after retry {attempt}",
                    event="startup.tenant_prewarm_retry",
                    data={
                        "tenant": tenant_name,
                        "attempt": attempt,
                        "max_attempts": TENANT_PREWARM_RETRY_MAX_ATTEMPTS,
                        "reason": readiness.reason,
                    },
                )
            logger.error(
                f"Startup tenant '{tenant_name}' exhausted background pre-warm retries",
                event="startup.tenant_prewarm_exhausted",
                data={"tenant": tenant_name, "max_attempts": TENANT_PREWARM_RETRY_MAX_ATTEMPTS},
            )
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
        logger.info(f"Pre-warming for startup tenant: {tenant_name}")

        try:
            async with tenant_context(tenant_name):
                tenant_db = await get_database()

                if not await probe_database(tenant_db):
                    self._record_tenant_failed(tenant_name, "database health check failed")
                    logger.error(
                        "Database health check failed during pre-warming",
                        event="startup.prewarm.database_unhealthy",
                        exc_info=False,
                    )
                    return

                async with session_scope(tenant_db, None) as session:  # boundary: startup pre-warm read
                    installed_oauth = await session.scalar(
                        text("SELECT EXISTS (SELECT 1 FROM mcp_servers WHERE available AND auth_type = 'oauth')")
                    )
                if installed_oauth:
                    validate_mcp_oauth_configuration(tenant_id=tenant_name)

                registry = self.registry
                if registry is None:  # startup() builds the registry before any tenant is pre-warmed.
                    raise RuntimeError("Tenant pre-warm ran before the agent registry was built")
                if AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED:
                    await registry.bootstrap_current_tenant(tenant_db)

                await registry.initialize()
                agent_count = await registry.get_agent_count()
                logger.info(f"Registry initialized with {agent_count} agents")

                tenant_state = await tenant_tools.get_tenant_state()
                assignment_count = tenant_state.active_tool_assignment_count()
                user_tool_count = len(tenant_state.list_user_tools())
                logger.info(f"Loaded {assignment_count} active tool-agent assignments and {user_tool_count} user tools")

                main_agent = await registry.get_agent_by_name(MAIN_AGENT_NAME)

                if main_agent:
                    logger.info(f"Main agent loaded: {main_agent.name} (ID: {main_agent._db_agent_id})")
                    tool_count = len(main_agent.get_tools())
                    logger.debug(f"Main agent loaded with {tool_count} tools")
                    self._record_tenant_ready(
                        tenant_name,
                        agent_count=agent_count,
                        main_agent_id=main_agent._db_agent_id,
                    )
                else:
                    self._record_tenant_failed(tenant_name, "MainAgent not found during pre-warming")
                    logger.error(
                        f"Main agent '{MAIN_AGENT_NAME}' not found during pre-warming",
                        event="startup.prewarm.main_agent_missing",
                    )

        # The KB catalog sync logged the lock contention and bootstrap_tenant
        # logged the failing step; these two branches only record readiness.
        except TenantBootstrapDeferred:
            self._record_tenant_deferred(tenant_name)
        except TenantBootstrapError as e:
            self._record_tenant_failed(tenant_name, f"tenant bootstrap failed at step '{e.step}'")
        except (AgentRegistryUnavailable, ImportError, RuntimeError, ValueError, OSError, SQLAlchemyError) as e:
            self._record_tenant_failed(tenant_name, str(e))
            logger.error(
                "Pre-warming failed for tenant",
                event="startup.prewarm.tenant_failed",
                data={"tenant": tenant_name, **exception_log_data(e)},
            )

    def _create_litellm_service(self) -> None:
        """Create and register LiteLLM service and BatchLLMService."""
        self.llm_service = get_llm_service()
        logger.debug("LiteLLM service registered")

        # Register batch service with the LLM service
        batch_service = BatchLLMService(self.llm_service)
        ServiceRegistry.register("batch_service", batch_service)
        logger.debug("BatchLLMService registered")

    def load_composition(self, *, create_services: bool) -> ExtensionLoadResult:
        """Discover and validate the same registrations for startup and the offline check."""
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
        discover_extension_prompts()

        # Extension descriptors must be registered before importing agent
        # implementations. Agent imports initialize prompt and artifact
        # discovery, which resolves descriptor-owned content roots.
        AgentFactory.ensure_implementations_registered()

        registered = AgentFactory.list_implementations()
        logger.info(f"Registered {len(registered)} agent types: {list(registered.keys())}")

        if create_services:
            self._create_litellm_service()
        self._load_code_definitions()

        # Built-in clients register through import-time decorators while tool
        # modules load. Apply explicit extension ownership only after those
        # imports complete so module order cannot silently reclaim a client.
        extension_contribution_registry.apply_client_overrides()

        validate_composition(registered)
        return extension_discovery

    def _load_code_definitions(self) -> None:
        """Import code-defined tool, mention and entity-resolver modules and register Core resolvers. Tenant-agnostic.

        Their decorators register into the process-wide registries. Tenant tool
        assignments and user-created tools load lazily via TenantToolState.
        """
        discovery = import_tool_modules()
        logger.info(f"Loaded {discovery.loaded_count} code-based tool modules")

        mention_discovery = load_mention_definitions()
        if mention_discovery.loaded_count:
            logger.info(f"Loaded {mention_discovery.loaded_count} mention content modules")

        ctx_discovery = import_context_modules()
        if ctx_discovery.loaded_count:
            logger.info(f"Loaded {ctx_discovery.loaded_count} context modules")
        if ctx_discovery.failed_count:
            raise RuntimeError(
                f"Failed to load {ctx_discovery.failed_count} context modules: {ctx_discovery.failed_modules}"
            )
        register_entity_resolver(SLACK_THREAD_REF_SYSTEM, resolve_slack_thread_entities)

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
        await close_database()
        logger.debug("All database connections closed")

        self._initialized = False
        logger.info("Shutdown complete")

    def is_initialized(self) -> bool:
        """Check if application is initialized."""
        return self._initialized


class _ApplicationSlot:
    """The process-wide application, created by the first ``get_application`` call."""

    __slots__ = ("instance",)

    def __init__(self) -> None:
        self.instance: Application | None = None


_application = _ApplicationSlot()


async def get_application() -> Application:
    """
    Return the process-wide application, running its startup on first use.

    No lock guards concurrent first calls: the lifespan is the only server caller.

    Raises:
        RuntimeError: If startup or configured tenant pre-warming fails
    """
    application = _application.instance
    if application is None:
        application = _application.instance = Application()

    if not application.is_initialized():
        await application.startup()

    return application
