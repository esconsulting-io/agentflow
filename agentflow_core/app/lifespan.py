import asyncio
from collections.abc import AsyncIterator
import contextlib
from contextlib import asynccontextmanager
import gc
import os
from typing import NoReturn

from fastapi import FastAPI
from psycopg import Error as PsycopgError

from agentflow_core.agent_mcp.run_service import maintain_runs
from agentflow_core.app.endpoints.shared import set_agent_registry
from agentflow_core.app.eval_improvement import register_eval_improvement
from agentflow_core.app.job_runtimes import register_app_job_runtimes
from agentflow_core.app.mcp_server.inbox.server import inbox_mcp_lifespan
from agentflow_core.app.mcp_server.oauth.config import report_deprecated_login_settings
from agentflow_core.app.mcp_server.server import agent_mcp_lifespan
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.app.middleware.auth.startup import report_auth_configuration
from agentflow_core.app.resource_authoring import register_resource_authoring_runtime
from agentflow_core.app.slack_http_dispatcher import register_app_slack_turn_handler_factory
from agentflow_core.bootstrap.startup import database_configured, get_application
from agentflow_core.budget.funder_runtime import close_funder_runtime, start_funder_runtime
from agentflow_core.config import environment as envvars
from agentflow_core.config.settings import (
    DB_MAX_CONNECTIONS_PER_PROCESS,
    LOCAL_DEVELOPMENT_ENVIRONMENTS,
    MCP_TOKEN_REFRESH_WORKER_ENABLED,
    MCP_TOKEN_REFRESH_WORKER_INTERVAL_SECONDS,
    MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED,
    MCP_TOOL_PROJECTION_REFRESH_WORKER_INTERVAL_SECONDS,
    REDIS_URL,
    settings,
)
from agentflow_core.database.connection import get_initialized_tenants
from agentflow_core.database.connection_budget import check_connection_ceiling, configured_connection_footprint
from agentflow_core.extensions.api_routes import mount_extension_api_routers
from agentflow_core.extensions.loader import load_configured_extensions
from agentflow_core.extensions.shutdown import run_extension_shutdown_hooks
from agentflow_core.knowledge import kb_registry
from agentflow_core.llm.counter_redis import close_llm_counter_redis
from agentflow_core.llm.http_client import (
    close_shared_http_client,
    get_shared_http_client,
    prewarm_provider_connections,
)
from agentflow_core.llm.provider_metadata_http import close_provider_metadata_client
from agentflow_core.mcp.session_pool import close_mcp_sessions
from agentflow_core.observability.backend import start_observability
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.outbox_service import OutboxQueue
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.streaming.capacity import mark_sse_shutting_down
from agentflow_core.tenant_discovery import resolve_business_tenants
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.result_cache import get_result_cache
from agentflow_core.tools.sandbox.probe import (
    customer_sandbox_required,
    customer_toolkits_enabled,
    probe_sandbox_runner,
)
from agentflow_core.tools.sandbox.pyodide_assets import resolve_pyodide_dir
from agentflow_core.tools.sandbox.sugarbun_sdk import sugarbun_runtime_ready
from agentflow_core.tools.sandbox.worker_pool import get_sandbox_worker_pool
from agentflow_core.tools.tool_pool import init_tool_pools, shutdown_tool_pools
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.utils.client_registry import client_pool_closers
from agentflow_core.utils.executors import configure_default_executor, shutdown_executors
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.workers import (
    conversation_run_reaper,
    mcp_projection_refresh_worker,
    mcp_token_refresh_worker,
    outbox_worker,
)
from agentflow_core.workers.batch_capacity import get_batch_job_background_capacity
from agentflow_core.workers.batch_worker import BatchJobWorker, batch_worker_poll_interval_seconds
from agentflow_core.workers.funder_recovery_worker import run_funder_recovery_worker
from agentflow_core.workers.outbox_worker import run_financial_projection_worker
from agentflow_core.workers.scheduled_job_handlers import register_all_handlers
from agentflow_core.workers.scheduled_job_worker import POLL_TENANT_TIMEOUT_SECONDS, poll_tenant
from agentflow_core.workers.supervision import (
    PerTenantPoller,
    report_heartbeats,
    run_per_tenant_poller,
    run_periodic,
    stop_supervised,
    supervise,
)
from agentflow_core.workers.tenant_provisioning_worker import run_tenant_provisioning_worker

logger = get_logger()

_WORKER_TENANT_DISCOVERY_INTERVAL_SECONDS = 60
WORKER_TENANT_DISCOVERY_TIMEOUT_SECONDS = 10


class _WorkerTenantDiscovery:
    """Cached worker tenants (refreshed off the hot loops), tenants removed since start, and the in-flight discovery."""

    __slots__ = ("discovered", "removed", "task")

    def __init__(self) -> None:
        self.discovered: frozenset[str] = frozenset()
        self.removed: frozenset[str] = frozenset()
        self.task: asyncio.Task[list[str]] | None = None


_worker_tenants = _WorkerTenantDiscovery()


def _explicit_worker_tenant_configured() -> bool:
    return any(var.get("").strip() for var in (envvars.TENANT, envvars.TENANT_NAMES, envvars.TENANT_DATABASES))


def resolve_worker_mode() -> str:
    """Return the validated process role for this replica.

    Local development keeps the historical ``both`` default so a single
    process serves HTTP and drains background work. Every non-local
    environment must choose a role explicitly: defaulting to ``both`` would
    duplicate every worker loop across API replicas, while defaulting to
    ``web`` would silently strand background work in single-replica installs.
    """
    if settings.WORKER_MODE is not None:
        return settings.WORKER_MODE
    if settings.ENVIRONMENT.strip().lower() in LOCAL_DEVELOPMENT_ENVIRONMENTS:
        return "both"
    raise RuntimeError(
        "WORKER_MODE must be explicitly set to one of: web, worker, both; omission defaults to both only when "
        f"ENVIRONMENT is one of: {', '.join(sorted(LOCAL_DEVELOPMENT_ENVIRONMENTS))}"
    )


def _report_budget_enforcement_unconfigured() -> None:
    """Surface a missing budget-enforcement Redis at boot, not mid-request.

    Budget enforcement is fail-closed: without ``REDIS_URL`` every LLM and
    embedding request is refused with a 503. During live testing this
    misconfiguration was only discoverable one failed request at a time, so
    name the consequence once, loudly, at startup.
    """
    if not REDIS_URL:
        logger.error(
            "REDIS_URL is not configured: budget enforcement is fail-closed, so every LLM and "
            "embedding request on this replica will be refused with HTTP 503 until REDIS_URL is set.",
            event="budget_enforcement.redis_unconfigured",
        )


def _start_observability() -> None:
    """Select the telemetry backend and start its exporters (Datadog LLM Observability, when enabled)."""
    backend = start_observability()
    if backend.notes:
        logger.warning(
            "Requested telemetry is off; install agentflow-backend[datadog] for Datadog",
            event="observability.backend_unavailable",
            data={"backend": backend.name, "reasons": list(backend.notes)},
        )


@asynccontextmanager
async def _agent_mcp_server_lifespan() -> AsyncIterator[None]:
    """Run the agent MCP transport task group only when agent MCP servers are enabled."""
    if not settings.AGENT_MCP_SERVER_ENABLED:
        yield
        return

    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(agent_mcp_lifespan())
        if settings.DECISION_INBOX_ENABLED:
            await stack.enter_async_context(inbox_mcp_lifespan())
        yield


def _report_connection_footprint(worker_mode: str) -> None:
    """Log this process's worst-case PostgreSQL connections; fail when over DB_MAX_CONNECTIONS_PER_PROCESS."""
    footprint = configured_connection_footprint()
    logger.info(
        f"PostgreSQL worst case for this process: {footprint.total} connections (WORKER_MODE={worker_mode})",
        event="database.connection_footprint",
        data={**footprint.log_data(), "worker_mode": worker_mode},
    )
    if not footprint.registry_enabled:
        logger.warning(
            f"DB_TENANT_REGISTRY_ENABLED is off: no process admission limit, so this process can open up to "
            f"{footprint.total} PostgreSQL connections",
            event="database.connection_footprint.unbounded",
            data={"total": footprint.total, "worker_mode": worker_mode},
        )
    check_connection_ceiling(footprint, DB_MAX_CONNECTIONS_PER_PROCESS)


def freeze_startup_heap() -> None:
    """Exempt everything startup loaded from later garbage collections, once per process.

    Modules, schemas and routes are over a million objects that live as long as the process. A full collection
    walks all of them on the event loop: about 0.9s of CPU, and several seconds on a busy host, during which no
    request progresses and a live chat stream can lose its replay journal (``RunEventJournal`` allows 2s).
    """
    if gc.get_freeze_count():
        return
    gc.collect()  # garbage left by startup must not be kept for good
    gc.freeze()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown events."""
    logger.info("Starting application initialization...")

    # Resolve the process role before initializing shared services or starting
    # any asynchronous work. A deployment configuration error must fail before
    # this replica can produce side effects.
    worker_mode = resolve_worker_mode()
    app.state.worker_mode = worker_mode
    logger.info(
        f"Application process role resolved (WORKER_MODE={worker_mode})",
        event="application.process_role.resolved",
        data={"worker_mode": worker_mode, "background_workers_enabled": worker_mode in {"worker", "both"}},
    )
    _report_connection_footprint(worker_mode)
    _report_budget_enforcement_unconfigured()
    report_auth_configuration()
    report_deprecated_login_settings()
    _start_observability()

    # Load extension-contributed code prices before serving;
    # Application.startup repeats this idempotently for non-ASGI callers.

    load_configured_extensions()

    # Dedicated, app-owned threadpools for blocking sync / sandboxed tools.
    # Created before any request or background worker can dispatch a tool so
    # they never fall back to the asyncio default executor (which is shared
    # process-wide with run_with_timeout and every other run_in_executor).

    init_tool_pools()
    # Size the default executor on purpose; S3 SDK calls use their own pool (framework.utils.executors).
    configure_default_executor(asyncio.get_running_loop())
    _check_customer_toolkit_sandbox(app)

    # Initialize with new database-driven architecture

    application = await get_application()

    # Application.initialize() completes the remaining extension-owned
    # discovery. Mount the validated HTTP surface before the lifespan yields
    # and this replica can serve requests or OpenAPI.

    mount_extension_api_routers(app, principal_dependencies=(get_current_principal, get_current_user))

    # Prewarm provider connections so the first real user request doesn't
    # pay the TCP+TLS handshake. Fire-and-forget with an internal timeout
    # budget — slow/unreachable providers must not block startup.
    app.state.prewarm_task = asyncio.create_task(_prewarm_llm_providers())

    # Store application instance globally for cleanup
    app.state.application = application

    # Set the database-backed registry for endpoints

    set_agent_registry(application.registry)

    register_app_slack_turn_handler_factory()

    register_app_job_runtimes()

    register_resource_authoring_runtime()

    register_eval_improvement(app)

    freeze_startup_heap()

    app.state.worker_tasks = []
    try:
        await start_funder_runtime()
        # WORKER_MODE controls which background tasks run in this process:
        #   "web"    — HTTP only, no background workers
        #   "both"   — HTTP serving + background workers
        #   "worker" — background workers only (still serves /health for probes)
        if worker_mode in ("both", "worker"):
            await _initialize_worker_tenant_names()

        if worker_mode in ("both", "worker"):
            if settings.AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED:
                app.state.worker_tasks.append(supervise("workers.tenant_provisioning", run_tenant_provisioning_worker))
            app.state.worker_tasks.append(supervise("workers.heartbeat_monitor", _run_heartbeat_monitor))
            app.state.worker_tasks.append(supervise("workers.tenant_discovery", _run_worker_tenant_discovery))
            logger.info("Worker tenant discovery refresh started")

            app.state.worker_tasks.append(supervise("workers.batch", _run_batch_worker))
            logger.info("Background batch worker started")

            app.state.worker_tasks.append(supervise("workers.approval_cleanup", _run_approval_cleanup))
            logger.info("Approval cleanup task started")

            app.state.worker_tasks.append(supervise("workers.expired_cache_cleanup", _run_expired_cache_cleanup))
            logger.info("Expired cache cleanup task started")

            app.state.worker_tasks.append(supervise("workers.scheduled_jobs", _run_scheduled_job_worker))
            logger.info("Scheduled job worker started")

            if REDIS_URL:
                redis_url = REDIS_URL
                app.state.worker_tasks.append(
                    supervise(
                        "workers.funder_recovery",
                        lambda: run_funder_recovery_worker(
                            redis_url, _get_all_tenant_names, project_financial_outbox=False
                        ),
                    )
                )
                logger.info(
                    "Dedicated funder reconciliation lane started; saved primary budgets initialize automatically"
                )

            app.state.worker_tasks.append(
                supervise(
                    "workers.financial_projection", lambda: run_financial_projection_worker(_get_all_tenant_names)
                )
            )
            app.state.worker_tasks.append(supervise("workers.outbox", _run_outbox_worker))
            logger.info("Persistence outbox worker started")

            app.state.worker_tasks.append(supervise("workers.conversation_run_reaper", _run_conversation_run_reaper))
            logger.info("Conversation run reaper started")

            if MCP_TOKEN_REFRESH_WORKER_ENABLED:
                app.state.worker_tasks.append(supervise("workers.mcp_token_refresh", _run_mcp_token_refresh_worker))
                logger.info("MCP OAuth token refresh worker started")
            else:
                logger.info("MCP OAuth token refresh worker disabled (MCP_TOKEN_REFRESH_WORKER_ENABLED=false)")
            if MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED:
                app.state.worker_tasks.append(
                    supervise("workers.mcp_projection_refresh", _run_mcp_projection_refresh_worker)
                )
                logger.info("MCP user tool projection refresh worker started")
            else:
                logger.info(
                    "MCP user tool projection refresh worker disabled "
                    "(MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED=false)"
                )
        else:
            logger.info(f"Background workers disabled (WORKER_MODE={worker_mode})")

        if worker_mode in ("web", "both"):
            await asyncio.to_thread(_prewarm_python)

        logger.info(f"Application startup complete (WORKER_MODE={worker_mode})")

        async with _agent_mcp_server_lifespan():
            yield
    finally:
        await _shutdown_application(app, application)


async def _shutdown_application(app: FastAPI, application) -> None:
    logger.info("Starting application shutdown cleanup...")

    # Reject new SSE streams immediately so the load balancer routes
    # them to a healthy replica. In-flight streams continue through the
    # drain window below — this flag only gates ``try_acquire_sse_slot``.

    mark_sse_shutting_down()

    SHUTDOWN_TASK_TIMEOUT = 5  # seconds per task
    # Every worker loop is cancelled at once and they stop together under one deadline (C27/CQ-026).
    if app.state.worker_tasks:
        still_running = await stop_supervised(app.state.worker_tasks, timeout_seconds=_WORKER_SHUTDOWN_TIMEOUT_SECONDS)
        logger.info(
            "Worker loops stopped",
            event="worker.shutdown.stopped",
            data={"loops": len(app.state.worker_tasks), "still_running": list(still_running)},
        )

    prewarm_task = getattr(app.state, "prewarm_task", None)
    if prewarm_task is not None and not prewarm_task.done():
        prewarm_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
            await asyncio.wait_for(prewarm_task, timeout=SHUTDOWN_TASK_TIMEOUT)

    # Stop accepting queued tool work before service/database teardown.
    # Blocking sync tools cannot be force-cancelled, so give running work
    # a bounded drain window without pinning the event loop forever.
    shutdown_executors()
    try:
        await shutdown_tool_pools(timeout=SHUTDOWN_TASK_TIMEOUT)
    except Exception as tool_pool_error:  # noqa: BLE001 — shutdown must not raise
        logger.error(
            "Error shutting down tool threadpools",
            event="lifespan.shutdown.tool_threadpools_failed",
            data=exception_log_data(tool_pool_error),
            exc_info=True,
        )

    # Drain any in-flight fire_and_forget background tasks before we
    # tear down database/service registries — otherwise a rolling
    # deploy can lose persistence writes (assistant text segments,
    # tool-result rows, attachment links, conversation titles) that
    # were scheduled while the worker was still draining requests.
    # 20s (up from 10s) gives those tasks enough headroom when the
    # DB is slow; in-flight SSE stream generators are closed by
    # uvicorn's graceful-shutdown path separately — the new
    # ``mark_sse_shutting_down`` gate rejects *new* stream acquires
    # so nothing fresh lands in ``_background_tasks`` past this
    # point.
    await drain_background_tasks(timeout=20.0)

    try:
        await application.shutdown()
        await _cleanup_knowledge_bases()
        # Note: application.shutdown() already invalidates the registry cache
        # and closes the database connection, so we don't repeat those here.
        await _cleanup_services()
    except Exception as cleanup_error:
        logger.error(
            "Error during shutdown cleanup",
            event="lifespan.shutdown.cleanup_failed",
            data=exception_log_data(cleanup_error),
            exc_info=True,
        )

    try:
        await close_funder_runtime()
        await close_llm_counter_redis()
    except Exception as redis_close_error:  # noqa: BLE001 — shutdown must not raise
        logger.error(
            "Error closing LiteLLM Redis clients",
            event="lifespan.shutdown.litellm_redis_close_failed",
            data=exception_log_data(redis_close_error),
            exc_info=True,
        )

    # Close the shared HTTP client in its own try block so it always
    # runs even if an earlier shutdown step (application.shutdown,
    # _cleanup_knowledge_bases, _cleanup_services) threw. ``h2``
    # connections left dangling can hold TCP sockets open past the
    # worker's exit and trigger provider-side "too many connections"
    # alerts during rolling deploys.
    try:
        await _close_shared_http_client()
    except Exception as http_close_error:  # noqa: BLE001 — shutdown must not raise
        logger.error(
            "Error closing shared HTTP client",
            event="lifespan.shutdown.http_client_close_failed",
            data=exception_log_data(http_close_error),
            exc_info=True,
        )

    await run_extension_shutdown_hooks(timeout_seconds=SHUTDOWN_TASK_TIMEOUT)

    logger.info("Application shutdown cleanup complete.")


def _prewarm_python() -> None:
    if os.path.isdir(resolve_pyodide_dir()) and sugarbun_runtime_ready():
        get_sandbox_worker_pool().prewarm()


def _check_customer_toolkit_sandbox(app: FastAPI) -> None:
    """Run the customer-toolkit sandbox probe once during startup."""

    if not customer_toolkits_enabled():
        app.state.customer_toolkit_sandbox = {"ready": False, "mode": "javascript", "disabled": True}
        logger.info("Customer toolkit sandbox probe skipped: customer toolkits disabled")
        return

    probe = probe_sandbox_runner()
    app.state.customer_toolkit_sandbox = probe.to_dict()
    if probe.ready:
        logger.info(
            "Customer toolkit JavaScript sandbox probe succeeded",
            event="customer_toolkit.sandbox.ready",
            data=probe.to_dict(),
        )
        return

    logger.warning(
        "Customer toolkit JavaScript sandbox probe failed",
        event="customer_toolkit.sandbox.unavailable",
        data=probe.to_dict(),
    )
    if customer_sandbox_required():
        raise RuntimeError(f"Customer toolkit {probe.mode} sandbox unavailable: {probe.error or 'unknown error'}")


async def _cleanup_knowledge_bases():
    """Clean up knowledge base resources."""
    try:
        kb_registry.clear(global_clear=True)
        logger.debug("Knowledge base cleanup completed")
    except Exception as e:
        logger.error(
            "Error cleaning up knowledge bases",
            event="lifespan.shutdown.kb_cleanup_failed",
            data=exception_log_data(e),
            exc_info=True,
        )


async def _prewarm_llm_providers() -> None:
    """Warm TCP+TLS to LLM providers so the first real request is fast.

    Runs as a background task so a slow or unreachable provider can't
    delay startup. ``prewarm_provider_connections`` has its own internal
    timeout budget; this outer try/except is purely defensive.
    """
    try:
        get_shared_http_client()
        await prewarm_provider_connections()
    except Exception:  # noqa: BLE001 — prewarm is best-effort, never fatal
        logger.debug("Provider connection prewarm failed", exc_info=True)


async def _close_shared_http_client() -> None:
    """Close shared HTTP clients at shutdown."""

    await close_mcp_sessions()
    try:
        await close_provider_metadata_client()
    except Exception as e:  # noqa: BLE001 — attempt the other independent cleanup owners
        logger.warning(
            "Error closing shared model inventory HTTP client",
            event="lifespan.shutdown.model_inventory_client_close_failed",
            data=exception_log_data(e),
            exc_info=True,
        )
    try:
        await close_shared_http_client()
    except Exception as e:  # noqa: BLE001 — shutdown path must not raise
        logger.debug(
            "Error closing shared LiteLLM HTTP client",
            event="lifespan.shutdown.litellm_http_client_close_failed",
            data=exception_log_data(e),
            exc_info=True,
        )
    for pool, close in tuple(client_pool_closers.items()):
        try:
            await close()
        except Exception as e:  # noqa: BLE001 — attempt every independent pool
            logger.debug(
                f"Error closing shared {pool}",
                event=f"lifespan.shutdown.{pool}_close_failed",
                data=exception_log_data(e),
                exc_info=True,
            )


def _get_all_tenant_names() -> set[str]:
    """Return cached discovery results plus tenants initialized in this process.

    The cache is initialized before worker loops start and refreshed separately,
    so hot polling loops never perform PostgreSQL discovery I/O.
    """

    if envvars.AGENTFLOW_TENANT_DISCOVERY_PROVIDER.get():
        return set(_worker_tenants.discovered)
    initialized_tenant_names = set(get_initialized_tenants()).difference(_worker_tenants.removed)
    return set(_worker_tenants.discovered).union(initialized_tenant_names)


async def _discover_worker_tenant_names() -> frozenset[str]:
    """Resolve worker tenants off the event loop using the shared precedence."""

    if not _explicit_worker_tenant_configured() and not database_configured():
        return frozenset()

    if _worker_tenants.task is None:
        _worker_tenants.task = asyncio.create_task(asyncio.to_thread(resolve_business_tenants))
    discovery_task = _worker_tenants.task
    try:
        tenant_names = await asyncio.wait_for(
            asyncio.shield(discovery_task),
            timeout=WORKER_TENANT_DISCOVERY_TIMEOUT_SECONDS,
        )
    finally:
        if discovery_task.done():
            _worker_tenants.task = None

    return frozenset(tenant_names)


async def _initialize_worker_tenant_names() -> None:
    """Populate the worker cache before any tenant-scoped loop starts."""

    _worker_tenants.removed = frozenset()

    try:
        _worker_tenants.discovered = await _discover_worker_tenant_names()
    except ValueError:
        if _explicit_worker_tenant_configured():
            raise
        _worker_tenants.discovered = frozenset()
        logger.warning(
            "Initial worker tenant discovery failed; starting with no cached tenants and retrying",
            event="worker_tenant_discovery_initial_failed",
            exc_info=True,
        )
        return
    except (TimeoutError, OSError, PsycopgError):
        _worker_tenants.discovered = frozenset()
        logger.warning(
            "Initial worker tenant discovery failed; starting with no cached tenants and retrying",
            event="worker_tenant_discovery_initial_failed",
            exc_info=True,
        )
        return

    logger.info(
        "Worker tenant discovery initialized",
        event="worker_tenant_discovery_initialized",
        data={"tenant_count": len(_worker_tenants.discovered)},
    )


async def _refresh_worker_tenant_names() -> None:
    """Refresh discovery; installation-owned admission pauses on failed refresh."""

    try:
        tenant_names = await _discover_worker_tenant_names()
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — isolate discovery failures and enforce the installation's admission policy
        if envvars.AGENTFLOW_TENANT_DISCOVERY_PROVIDER.get():
            _worker_tenants.removed = _worker_tenants.removed.union(_worker_tenants.discovered)
            _worker_tenants.discovered = frozenset()
        logger.warning(
            "Worker tenant discovery refresh failed",
            event="worker_tenant_discovery_refresh_failed",
            data={"tenant_count": len(_worker_tenants.discovered)},
            exc_info=True,
        )
        return

    if tenant_names != _worker_tenants.discovered:
        removed_tenant_names = _worker_tenants.discovered.difference(tenant_names)
        logger.info(
            "Worker tenant discovery changed",
            event="worker_tenant_discovery_changed",
            data={
                "previous_tenant_count": len(_worker_tenants.discovered),
                "removed_tenant_count": len(removed_tenant_names),
                "tenant_count": len(tenant_names),
            },
        )
        _worker_tenants.removed = _worker_tenants.removed.union(removed_tenant_names).difference(tenant_names)
        _worker_tenants.discovered = tenant_names


async def _run_heartbeat_monitor() -> NoReturn:
    """Publish each worker loop's heartbeat age and warn when one stops finishing passes (CQ-026)."""

    async def report() -> None:
        report_heartbeats()

    await run_periodic(
        "workers.heartbeat_monitor",
        report,
        interval_seconds=_HEARTBEAT_MONITOR_INTERVAL_SECONDS,
        timeout_seconds=_HEARTBEAT_MONITOR_INTERVAL_SECONDS,
        sleep_first=True,
    )


async def _run_worker_tenant_discovery() -> NoReturn:
    """Refresh the shared worker tenant cache without multiplying per-loop I/O."""
    await run_periodic(
        "workers.tenant_discovery",
        _refresh_worker_tenant_names,
        interval_seconds=_WORKER_TENANT_DISCOVERY_INTERVAL_SECONDS,
        timeout_seconds=_WORKER_TENANT_DISCOVERY_INTERVAL_SECONDS,
        sleep_first=True,
    )


_WORKER_CONCURRENCY = settings.WORKER_CONCURRENCY
# One deadline for all worker loops together. The batch loop needs the longest: it gives its in-flight background jobs
# four seconds to finish, then five seconds for cancellation cleanup.
_WORKER_SHUTDOWN_TIMEOUT_SECONDS = 10.0
_HEARTBEAT_MONITOR_INTERVAL_SECONDS = 60
# A batch poll dispatches jobs as background tasks; the poll itself only claims and recovers rows and polls submitted
# provider batches, so five minutes bounds a stuck tenant without cutting off real work.
_BATCH_POLL_TENANT_TIMEOUT_SECONDS = 300
_APPROVAL_CLEANUP_INTERVAL_SECONDS = 60
_APPROVAL_CLEANUP_TENANT_TIMEOUT_SECONDS = 60
_EXPIRED_CACHE_CLEANUP_INTERVAL_SECONDS = 3600
_EXPIRED_CACHE_CLEANUP_TENANT_TIMEOUT_SECONDS = 300
_SCHEDULED_JOB_POLL_INTERVAL_SECONDS = 60
_OUTBOX_TENANT_TIMEOUT_SECONDS = 30
_RUN_REAPER_INTERVAL_SECONDS = 60
_RUN_REAPER_STEP_TIMEOUT_SECONDS = 30
_MCP_TOKEN_REFRESH_TENANT_TIMEOUT_SECONDS = 60
_MCP_PROJECTION_REFRESH_TENANT_TIMEOUT_SECONDS = 120


async def _run_batch_worker() -> NoReturn:
    """Poll queued background tasks across all known tenants concurrently."""

    workers: dict[str, BatchJobWorker] = {}
    background_capacity = get_batch_job_background_capacity()
    sem = asyncio.Semaphore(_WORKER_CONCURRENCY)
    warned_missing_tenants = False

    async def stop_removed_workers(tenant_names: frozenset[str]) -> None:
        nonlocal warned_missing_tenants
        removed_worker_items = [(name, workers.pop(name)) for name in sorted(set(workers).difference(tenant_names))]
        if removed_worker_items:

            async def _shutdown_removed_worker(worker: BatchJobWorker) -> None:
                async with sem:
                    await worker.shutdown_background_tasks()

            shutdown_results = await asyncio.gather(
                *(_shutdown_removed_worker(worker) for _, worker in removed_worker_items),
                return_exceptions=True,
            )
            for (tenant_name, _), result in zip(removed_worker_items, shutdown_results, strict=True):
                if isinstance(result, BaseException):
                    logger.warning(
                        "Failed to stop batch worker for removed tenant",
                        event="worker_tenant_removal_failed",
                        data={"tenant": tenant_name},
                        exc_info=(type(result), result, result.__traceback__),
                    )
                else:
                    logger.info(
                        "Stopped batch worker for removed tenant",
                        event="worker_tenant_removed",
                        data={"tenant": tenant_name},
                    )
        if not tenant_names:
            if not warned_missing_tenants:
                logger.warning(
                    "Background batch worker has no tenant databases to poll yet", event="worker.batch.no_tenants"
                )
                warned_missing_tenants = True
        else:
            warned_missing_tenants = False

    async def poll(name: str) -> None:
        worker = workers.get(name)
        if worker is None:
            worker = BatchJobWorker(tenant=name, background_capacity=background_capacity)
            workers[name] = worker
        await worker.poll()

    try:
        await run_per_tenant_poller(
            PerTenantPoller(
                name="workers.batch",
                poll=poll,
                interval_seconds=batch_worker_poll_interval_seconds(),
                tenant_timeout_seconds=_BATCH_POLL_TENANT_TIMEOUT_SECONDS,
                concurrency=_WORKER_CONCURRENCY,
                before_pass=stop_removed_workers,
            ),
            _get_all_tenant_names,
        )
    finally:
        if workers:
            await asyncio.gather(
                *(worker.shutdown_background_tasks(drain_seconds=4.0) for worker in workers.values()),
                return_exceptions=True,
            )


async def _cleanup_tenant_approvals(tenant_name: str) -> None:
    manager = get_approval_manager()
    expired = await manager.cleanup_expired_requests()
    orphaned = await manager.cleanup_orphaned_requests()
    resolved_markers = await manager.cleanup_resolved_markers()
    if expired or orphaned or resolved_markers:
        logger.info(
            "Approval cleanup resolved requests",
            event="worker.approval_cleanup.resolved",
            data={
                "tenant": tenant_name,
                "expired": expired,
                "orphaned": orphaned,
                "resolved_markers": resolved_markers,
            },
        )


async def _run_approval_cleanup() -> NoReturn:
    """Resolve expired or orphaned approvals and repair terminal approval attention."""
    await run_per_tenant_poller(
        PerTenantPoller(
            name="workers.approval_cleanup",
            poll=_cleanup_tenant_approvals,
            interval_seconds=_APPROVAL_CLEANUP_INTERVAL_SECONDS,
            tenant_timeout_seconds=_APPROVAL_CLEANUP_TENANT_TIMEOUT_SECONDS,
            concurrency=1,
            sleep_first=True,
        ),
        _get_all_tenant_names,
    )


async def _run_expired_cache_cleanup() -> NoReturn:
    """Periodically delete expired entries from the result cache."""
    cache = get_result_cache()

    async def cleanup(_tenant_name: str) -> None:
        await cache.cleanup_expired()

    await run_per_tenant_poller(
        PerTenantPoller(
            name="workers.expired_cache_cleanup",
            poll=cleanup,
            interval_seconds=_EXPIRED_CACHE_CLEANUP_INTERVAL_SECONDS,
            tenant_timeout_seconds=_EXPIRED_CACHE_CLEANUP_TENANT_TIMEOUT_SECONDS,
            concurrency=1,
            sleep_first=True,
        ),
        _get_all_tenant_names,
    )


async def _run_scheduled_job_worker() -> NoReturn:
    """Poll for due scheduled jobs across all known tenants concurrently."""
    register_all_handlers()
    await run_per_tenant_poller(
        PerTenantPoller(
            name="workers.scheduled_jobs",
            poll=poll_tenant,
            interval_seconds=_SCHEDULED_JOB_POLL_INTERVAL_SECONDS,
            tenant_timeout_seconds=POLL_TENANT_TIMEOUT_SECONDS,
            concurrency=_WORKER_CONCURRENCY,
        ),
        _get_all_tenant_names,
    )


async def _poll_general_outbox(name: str) -> int:
    return await outbox_worker.poll_tenant(name, queue=OutboxQueue.GENERAL)


async def _run_outbox_worker() -> NoReturn:
    """Drain persistence_outbox rows across all known tenants concurrently.

    Productive passes continue draining. Empty/error passes idle for ten seconds. Each tenant has its own time
    budget, so one slow tenant cannot starve the others or strand projections behind a timer.
    """
    await run_per_tenant_poller(
        PerTenantPoller(
            name="workers.outbox",
            poll=_poll_general_outbox,
            interval_seconds=outbox_worker.IDLE_POLL_SECONDS,
            tenant_timeout_seconds=_OUTBOX_TENANT_TIMEOUT_SECONDS,
            concurrency=_WORKER_CONCURRENCY,
            bind_tenant_context=False,
            drain_while_productive=True,
        ),
        _get_all_tenant_names,
    )


async def _reap_tenant_runs(name: str) -> None:
    async with asyncio.timeout(_RUN_REAPER_STEP_TIMEOUT_SECONDS):
        await conversation_run_reaper.poll_tenant(name)
    async with asyncio.timeout(_RUN_REAPER_STEP_TIMEOUT_SECONDS):
        expired, deleted = await maintain_runs()
    if expired or deleted:
        logger.info(
            "Agent MCP run maintenance completed",
            event="agent_mcp.runs.maintained",
            data={"tenant": name, "expired": expired, "deleted": deleted},
        )


async def _run_conversation_run_reaper() -> NoReturn:
    """Terminalise abandoned conversation runs across all known tenants.

    The poll interval is deliberately coarse: the staleness window is measured in minutes, so a sweep that lags it
    by a minute costs nothing, while a tight loop would query a table that is empty of stale rows when healthy.
    """
    await run_per_tenant_poller(
        PerTenantPoller(
            name="workers.conversation_run_reaper",
            poll=_reap_tenant_runs,
            interval_seconds=_RUN_REAPER_INTERVAL_SECONDS,
            tenant_timeout_seconds=2 * _RUN_REAPER_STEP_TIMEOUT_SECONDS,
            concurrency=_WORKER_CONCURRENCY,
        ),
        _get_all_tenant_names,
    )


async def _run_mcp_token_refresh_worker() -> NoReturn:
    """Proactively refresh expiring MCP OAuth credentials across all tenants.

    The single-flight refresh lock makes this safe alongside request-path refreshes.
    """
    await run_per_tenant_poller(
        PerTenantPoller(
            name="workers.mcp_token_refresh",
            poll=mcp_token_refresh_worker.poll_tenant,
            interval_seconds=MCP_TOKEN_REFRESH_WORKER_INTERVAL_SECONDS,
            tenant_timeout_seconds=_MCP_TOKEN_REFRESH_TENANT_TIMEOUT_SECONDS,
            concurrency=_WORKER_CONCURRENCY,
            bind_tenant_context=False,
        ),
        _get_all_tenant_names,
    )


async def _run_mcp_projection_refresh_worker() -> NoReturn:
    """Refresh stale per-user MCP projections across initialized tenants."""
    await run_per_tenant_poller(
        PerTenantPoller(
            name="workers.mcp_projection_refresh",
            poll=mcp_projection_refresh_worker.poll_tenant,
            interval_seconds=MCP_TOOL_PROJECTION_REFRESH_WORKER_INTERVAL_SECONDS,
            tenant_timeout_seconds=_MCP_PROJECTION_REFRESH_TENANT_TIMEOUT_SECONDS,
            concurrency=_WORKER_CONCURRENCY,
            bind_tenant_context=False,
        ),
        _get_all_tenant_names,
    )


async def _cleanup_services():
    """Clean up service registry resources."""
    try:
        services = ServiceRegistry.all()
        for service_name, service in services.items():
            try:
                if hasattr(service, "cleanup"):
                    if asyncio.iscoroutinefunction(service.cleanup):
                        await service.cleanup()
                    else:
                        service.cleanup()
            except Exception as service_error:
                logger.error(
                    "Error cleaning up service",
                    event="lifespan.shutdown.service_cleanup_failed",
                    data={"service_name": service_name, **exception_log_data(service_error)},
                    exc_info=True,
                )

        ServiceRegistry.clear()
        logger.debug("Service cleanup completed")
    except Exception as e:
        logger.error(
            "Error cleaning up services",
            event="lifespan.shutdown.services_cleanup_failed",
            data=exception_log_data(e),
            exc_info=True,
        )
