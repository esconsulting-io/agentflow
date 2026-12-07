import asyncio
from collections.abc import AsyncIterator
import contextlib
from contextlib import asynccontextmanager
import sys

from fastapi import FastAPI

from app.middleware.auth0_middleware import get_current_principal, get_current_user
from config import environment as envvars
from config.settings import LOCAL_DEVELOPMENT_ENVIRONMENTS, REDIS_URL, settings
from framework.knowledge import kb_registry
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry
from framework.utils.async_tasks import drain_background_tasks

logger = get_logger()

_WORKER_TENANT_DISCOVERY_INTERVAL_SECONDS = 60
_WORKER_TENANT_DISCOVERY_TIMEOUT_SECONDS = 10
_discovered_worker_tenant_names: frozenset[str] = frozenset()
_removed_worker_tenant_names: frozenset[str] = frozenset()
_worker_tenant_discovery_task: asyncio.Task[list[str]] | None = None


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
        "WORKER_MODE must be explicitly set to one of: web, worker, both "
        f"when ENVIRONMENT={settings.ENVIRONMENT!r}; omission defaults to both only in local development"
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


def _enable_llmobs() -> None:
    """Enable Datadog LLM Observability if configured."""
    if envvars.DD_LLMOBS_ENABLED.get("").strip().lower() not in {"1", "true", "yes", "on"}:
        return
    try:
        from ddtrace.llmobs import LLMObs

        ml_app = envvars.DD_LLMOBS_ML_APP.get() or envvars.DD_SERVICE.get() or "agentflow"
        LLMObs.enable(ml_app=ml_app)
        logger.info(f"Datadog LLM Observability enabled (ml_app={ml_app})")
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        logger.warning(
            "Failed to enable Datadog LLM Observability",
            event="llmobs.enable_failed",
            data={"error_type": type(error).__name__},
            exc_info=True,
        )


@asynccontextmanager
async def _agent_mcp_server_lifespan() -> AsyncIterator[None]:
    """Run the agent MCP transport task group only when agent MCP servers are enabled."""
    if not settings.AGENT_MCP_SERVER_ENABLED:
        yield
        return
    from app.mcp_server.server import agent_mcp_lifespan

    async with agent_mcp_lifespan():
        yield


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
    _report_budget_enforcement_unconfigured()
    _enable_llmobs()

    # Load extension-contributed code prices before serving;
    # Application.startup repeats this idempotently for non-ASGI callers.
    from framework.extensions.loader import load_configured_extensions

    load_configured_extensions()

    # Dedicated, app-owned threadpools for blocking sync / sandboxed tools.
    # Created before any request or background worker can dispatch a tool so
    # they never fall back to the asyncio default executor (which is shared
    # process-wide with run_with_timeout and every other run_in_executor).
    from framework.tools.tool_pool import init_tool_pools

    init_tool_pools()
    _check_customer_toolkit_sandbox(app)

    # Initialize with new database-driven architecture
    from framework.bootstrap.startup import get_application

    application = await get_application()

    # Application.initialize() completes the remaining extension-owned
    # discovery. Mount the validated HTTP surface before the lifespan yields
    # and this replica can serve requests or OpenAPI.
    from framework.extensions.api_routes import mount_extension_api_routers

    mount_extension_api_routers(app, principal_dependencies=(get_current_principal, get_current_user))

    # Prewarm provider connections so the first real user request doesn't
    # pay the TCP+TLS handshake. Fire-and-forget with an internal timeout
    # budget — slow/unreachable providers must not block startup.
    app.state.prewarm_task = asyncio.create_task(_prewarm_llm_providers())

    # Store application instance globally for cleanup
    app.state.application = application

    # Set the database-backed registry for endpoints
    from app.endpoints.shared import set_agent_registry

    set_agent_registry(application.registry)

    from app.slack_http_dispatcher import register_app_slack_turn_handler_factory

    register_app_slack_turn_handler_factory()

    from app.job_runtimes import register_app_job_runtimes

    register_app_job_runtimes()

    from app.resource_authoring import register_resource_authoring_runtime

    register_resource_authoring_runtime()

    app.state.worker_tasks = []
    try:
        from framework.budget.funder_runtime import start_funder_runtime

        await start_funder_runtime()
        # WORKER_MODE controls which background tasks run in this process:
        #   "web"    — HTTP only, no background workers
        #   "both"   — HTTP serving + background workers
        #   "worker" — background workers only (still serves /health for probes)
        if worker_mode in ("both", "worker"):
            await _initialize_worker_tenant_names()

        if worker_mode in ("both", "worker"):
            if settings.AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED:
                from framework.database.tenant_provisioning_jobs import run_tenant_provisioning_worker

                app.state.worker_tasks.append(asyncio.create_task(run_tenant_provisioning_worker()))
            app.state.worker_tasks.append(asyncio.create_task(_run_worker_tenant_discovery()))
            logger.info("Worker tenant discovery refresh started")

            app.state.worker_tasks.append(asyncio.create_task(_run_batch_worker()))
            logger.info("Background batch worker started")

            app.state.worker_tasks.append(asyncio.create_task(_run_approval_cleanup()))
            logger.info("Approval cleanup task started")

            app.state.worker_tasks.append(asyncio.create_task(_run_expired_cache_cleanup()))
            logger.info("Expired cache cleanup task started")

            app.state.worker_tasks.append(asyncio.create_task(_run_scheduled_job_worker()))
            logger.info("Scheduled job worker started")

            if REDIS_URL:
                from framework.workers.funder_recovery_worker import run_funder_recovery_worker

                app.state.worker_tasks.append(
                    asyncio.create_task(
                        run_funder_recovery_worker(REDIS_URL, _get_all_tenant_names, project_financial_outbox=False)
                    )
                )
                logger.info(
                    "Dedicated funder reconciliation lane started; saved primary budgets initialize automatically"
                )

            from framework.workers.outbox_worker import run_financial_projection_worker

            app.state.worker_tasks.append(asyncio.create_task(run_financial_projection_worker(_get_all_tenant_names)))
            app.state.worker_tasks.append(asyncio.create_task(_run_outbox_worker()))
            logger.info("Persistence outbox worker started")

            app.state.worker_tasks.append(asyncio.create_task(_run_conversation_run_reaper()))
            logger.info("Conversation run reaper started")

            from config.settings import (
                MCP_TOKEN_REFRESH_WORKER_ENABLED,
                MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED,
            )

            if MCP_TOKEN_REFRESH_WORKER_ENABLED:
                app.state.worker_tasks.append(asyncio.create_task(_run_mcp_token_refresh_worker()))
                logger.info("MCP OAuth token refresh worker started")
            else:
                logger.info("MCP OAuth token refresh worker disabled (MCP_TOKEN_REFRESH_WORKER_ENABLED=false)")
            if MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED:
                app.state.worker_tasks.append(asyncio.create_task(_run_mcp_projection_refresh_worker()))
                logger.info("MCP user tool projection refresh worker started")
            else:
                logger.info(
                    "MCP user tool projection refresh worker disabled "
                    "(MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED=false)"
                )
        else:
            logger.info(f"Background workers disabled (WORKER_MODE={worker_mode})")

        logger.info(f"Application startup complete (WORKER_MODE={worker_mode})")

        async with _agent_mcp_server_lifespan():
            yield
    finally:
        logger.info("Starting application shutdown cleanup...")

        # Reject new SSE streams immediately so the load balancer routes
        # them to a healthy replica. In-flight streams continue through the
        # drain window below — this flag only gates ``try_acquire_sse_slot``.
        from framework.streaming.capacity import mark_sse_shutting_down

        mark_sse_shutting_down()

        SHUTDOWN_TASK_TIMEOUT = 5  # seconds per task
        for task in reversed(app.state.worker_tasks):
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                    await asyncio.wait_for(task, timeout=SHUTDOWN_TASK_TIMEOUT)
        if app.state.worker_tasks:
            logger.info(f"All {len(app.state.worker_tasks)} worker tasks stopped")

        prewarm_task = getattr(app.state, "prewarm_task", None)
        if prewarm_task is not None and not prewarm_task.done():
            prewarm_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(prewarm_task, timeout=SHUTDOWN_TASK_TIMEOUT)

        # Stop accepting queued tool work before service/database teardown.
        # Blocking sync tools cannot be force-cancelled, so give running work
        # a bounded drain window without pinning the event loop forever.
        try:
            from framework.tools.tool_pool import shutdown_tool_pools

            await shutdown_tool_pools(timeout=SHUTDOWN_TASK_TIMEOUT)
        except Exception as tool_pool_error:  # noqa: BLE001 — shutdown must not raise
            logger.error(
                f"Error shutting down tool threadpools: {tool_pool_error}",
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
                f"Error during shutdown cleanup: {cleanup_error}",
                exc_info=True,
            )

        try:
            from framework.budget.funder_runtime import close_funder_runtime
            from framework.llm.litellm_service import close_llm_counter_redis

            await close_funder_runtime()
            await close_llm_counter_redis()
        except Exception as redis_close_error:  # noqa: BLE001 — shutdown must not raise
            logger.error(
                f"Error closing LiteLLM Redis clients: {redis_close_error}",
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
                f"Error closing shared HTTP client: {http_close_error}",
                exc_info=True,
            )

        from framework.extensions.shutdown import run_extension_shutdown_hooks

        await run_extension_shutdown_hooks(timeout_seconds=SHUTDOWN_TASK_TIMEOUT)

        logger.info("Application shutdown cleanup complete.")


def _check_customer_toolkit_sandbox(app: FastAPI) -> None:
    """Run the customer-toolkit sandbox probe once during startup."""
    from framework.tools.sandbox.probe import (
        customer_sandbox_required,
        customer_toolkits_enabled,
        probe_sandbox_runner,
    )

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
        "Customer toolkit Deno sandbox probe failed",
        event="customer_toolkit.sandbox.unavailable",
        data=probe.to_dict(),
    )
    if customer_sandbox_required():
        raise RuntimeError(f"Customer toolkit Deno sandbox unavailable: {probe.error or 'unknown error'}")


async def _cleanup_knowledge_bases():
    """Clean up knowledge base resources."""
    try:
        kb_registry.clear(global_clear=True)
        logger.debug("Knowledge base cleanup completed")
    except Exception as e:
        logger.error(f"Error cleaning up knowledge bases: {e}", exc_info=True)


async def _prewarm_llm_providers() -> None:
    """Warm TCP+TLS to LLM providers so the first real request is fast.

    Runs as a background task so a slow or unreachable provider can't
    delay startup. ``prewarm_provider_connections`` has its own internal
    timeout budget; this outer try/except is purely defensive.
    """
    try:
        from framework.llm.http_client import get_shared_http_client, prewarm_provider_connections

        get_shared_http_client()
        await prewarm_provider_connections()
    except Exception:  # noqa: BLE001 — prewarm is best-effort, never fatal
        logger.debug("Provider connection prewarm failed", exc_info=True)


async def _close_shared_http_client() -> None:
    """Close shared HTTP clients at shutdown."""
    from framework.mcp.session_pool import close_mcp_sessions

    await close_mcp_sessions()
    try:
        from framework.llm.provider_metadata_http import close_provider_metadata_client

        await close_provider_metadata_client()
    except Exception as e:  # noqa: BLE001 — attempt the other independent cleanup owners
        logger.warning(f"Error closing shared model inventory HTTP client: {e}")
    try:
        from framework.llm.http_client import close_shared_http_client

        await close_shared_http_client()
    except Exception as e:  # noqa: BLE001 — shutdown path must not raise
        logger.debug(f"Error closing shared LiteLLM HTTP client: {e}")
    try:
        if search_web_module := sys.modules.get("tools.research.search_web"):
            await search_web_module.close_web_search_http_clients()
    except Exception as e:  # noqa: BLE001 — shutdown path must not raise
        logger.debug(f"Error closing shared web search HTTP client: {e}")
    try:
        if url_context_module := sys.modules.get("tools.research.url_context"):
            await url_context_module.close_url_context_sessions()
    except Exception as e:  # noqa: BLE001 — shutdown path must not raise
        logger.debug(f"Error closing shared URL context sessions: {e}")


def _get_all_tenant_names() -> set[str]:
    """Return cached discovery results plus tenants initialized in this process.

    The cache is initialized before worker loops start and refreshed separately,
    so hot polling loops never perform PostgreSQL discovery I/O.
    """
    from framework.database.connection import get_initialized_tenants

    initialized_tenant_names = set(get_initialized_tenants()).difference(_removed_worker_tenant_names)
    return set(_discovered_worker_tenant_names).union(initialized_tenant_names)


async def _discover_worker_tenant_names() -> frozenset[str]:
    """Resolve worker tenants off the event loop using the shared precedence."""
    global _worker_tenant_discovery_task

    from framework.bootstrap.startup import database_configured

    if not _explicit_worker_tenant_configured() and not database_configured():
        return frozenset()

    from framework.tenant_discovery import resolve_business_tenants

    if _worker_tenant_discovery_task is None:
        _worker_tenant_discovery_task = asyncio.create_task(asyncio.to_thread(resolve_business_tenants))
    discovery_task = _worker_tenant_discovery_task
    try:
        tenant_names = await asyncio.wait_for(
            asyncio.shield(discovery_task),
            timeout=_WORKER_TENANT_DISCOVERY_TIMEOUT_SECONDS,
        )
    finally:
        if discovery_task.done():
            _worker_tenant_discovery_task = None

    return frozenset(tenant_names)


async def _initialize_worker_tenant_names() -> None:
    """Populate the worker cache before any tenant-scoped loop starts."""
    global _discovered_worker_tenant_names, _removed_worker_tenant_names

    from psycopg import Error as PsycopgError

    _removed_worker_tenant_names = frozenset()

    try:
        _discovered_worker_tenant_names = await _discover_worker_tenant_names()
    except ValueError:
        if _explicit_worker_tenant_configured():
            raise
        _discovered_worker_tenant_names = frozenset()
        logger.warning(
            "Initial worker tenant discovery failed; starting with no cached tenants and retrying",
            event="worker_tenant_discovery_initial_failed",
            exc_info=True,
        )
        return
    except (TimeoutError, OSError, PsycopgError):
        _discovered_worker_tenant_names = frozenset()
        logger.warning(
            "Initial worker tenant discovery failed; starting with no cached tenants and retrying",
            event="worker_tenant_discovery_initial_failed",
            exc_info=True,
        )
        return

    logger.info(
        "Worker tenant discovery initialized",
        event="worker_tenant_discovery_initialized",
        data={"tenant_count": len(_discovered_worker_tenant_names)},
    )


async def _run_worker_tenant_discovery() -> None:
    """Refresh the shared worker tenant cache without multiplying per-loop I/O."""
    global _discovered_worker_tenant_names, _removed_worker_tenant_names

    while True:
        await asyncio.sleep(_WORKER_TENANT_DISCOVERY_INTERVAL_SECONDS)
        try:
            tenant_names = await _discover_worker_tenant_names()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — refresh must retain last-good tenants after unexpected failures
            logger.warning(
                "Worker tenant discovery refresh failed; retaining previous tenants",
                event="worker_tenant_discovery_refresh_failed",
                data={"tenant_count": len(_discovered_worker_tenant_names)},
                exc_info=True,
            )
            continue

        if tenant_names != _discovered_worker_tenant_names:
            removed_tenant_names = _discovered_worker_tenant_names.difference(tenant_names)
            logger.info(
                "Worker tenant discovery changed",
                event="worker_tenant_discovery_changed",
                data={
                    "previous_tenant_count": len(_discovered_worker_tenant_names),
                    "removed_tenant_count": len(removed_tenant_names),
                    "tenant_count": len(tenant_names),
                },
            )
            _removed_worker_tenant_names = _removed_worker_tenant_names.union(removed_tenant_names).difference(
                tenant_names
            )
            _discovered_worker_tenant_names = tenant_names


_WORKER_CONCURRENCY = settings.WORKER_CONCURRENCY


async def _run_batch_worker() -> None:
    """Poll queued background tasks across all known tenants concurrently."""
    from framework.database.connection import tenant_context
    from framework.workers.batch_capacity import get_batch_job_background_capacity
    from framework.workers.batch_worker import BatchJobWorker, batch_worker_poll_interval_seconds

    POLL_INTERVAL = batch_worker_poll_interval_seconds()
    workers: dict[str, BatchJobWorker] = {}
    background_capacity = get_batch_job_background_capacity()
    sem = asyncio.Semaphore(_WORKER_CONCURRENCY)
    warned_missing_tenants = False

    try:
        while True:
            try:
                tenant_names = _get_all_tenant_names()

                removed_workers = set(workers).difference(tenant_names)
                if removed_workers:
                    removed_worker_items = [
                        (tenant_name, workers.pop(tenant_name)) for tenant_name in sorted(removed_workers)
                    ]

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
                        logger.warning("Background batch worker has no tenant databases to poll yet")
                        warned_missing_tenants = True
                else:
                    warned_missing_tenants = False

                    # Each ``_poll_tenant`` runs in its own ``asyncio.Task`` (via
                    # ``gather``), which inherits a fresh copy of the caller's
                    # ``contextvars.Context`` at task creation. Sibling tasks
                    # cannot see each other's ``set_current_tenant`` calls, and
                    # the outer worker task never sets the contextvar — so the
                    # per-iteration leak assertion we'd otherwise add here would
                    # be dead code. ``tenant_context`` guarantees reset within
                    # the task even if ``worker.poll`` raises.
                    async def _poll_tenant(name: str) -> None:
                        async with sem, tenant_context(name):
                            try:
                                worker = workers.get(name)
                                if worker is None:
                                    worker = BatchJobWorker(tenant=name, background_capacity=background_capacity)
                                    workers[name] = worker
                                await worker.poll()
                            except Exception:
                                logger.error(f"Batch worker poll failed for tenant {name}", exc_info=True)

                    await asyncio.gather(*[_poll_tenant(t) for t in sorted(tenant_names)])
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("Batch worker poll error", exc_info=True)

            await asyncio.sleep(POLL_INTERVAL)
    finally:
        if workers:
            await asyncio.gather(
                *(worker.shutdown_background_tasks() for worker in workers.values()),
                return_exceptions=True,
            )


async def _run_approval_cleanup() -> None:
    """Resolve expired or orphaned approvals and repair terminal approval attention."""
    from framework.database.connection import tenant_context
    from framework.services.approval_manager import get_approval_manager

    CLEANUP_INTERVAL = 60

    while True:
        try:
            await asyncio.sleep(CLEANUP_INTERVAL)
            tenant_names = _get_all_tenant_names()
            if tenant_names:
                for tenant_name in sorted(tenant_names):
                    async with tenant_context(tenant_name):
                        manager = get_approval_manager()
                        expired = await manager.cleanup_expired_requests()
                        orphaned = await manager.cleanup_orphaned_requests()
                        resolved_markers = await manager.cleanup_resolved_markers()
                        if expired or orphaned or resolved_markers:
                            logger.info(
                                f"Approval cleanup for tenant {tenant_name}: expired={expired}, "
                                f"orphaned={orphaned}, resolved_markers={resolved_markers}"
                            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Approval cleanup error", exc_info=True)


async def _run_expired_cache_cleanup() -> None:
    """Periodically delete expired entries from the result cache."""
    from framework.database.connection import get_current_tenant, tenant_context
    from framework.tools.result_cache import get_result_cache

    CLEANUP_INTERVAL = 3600  # 1 hour
    cache = get_result_cache()

    while True:
        try:
            await asyncio.sleep(CLEANUP_INTERVAL)
            tenant_names = _get_all_tenant_names()
            if not tenant_names:
                logger.debug("Expired cache cleanup: no tenants to process")
                continue
            for tenant_name in sorted(tenant_names):
                # Sequential loop — the assert fires if a prior iteration
                # failed to reset. ``tenant_context`` enforces the reset
                # even on exception, so the assert is defense-in-depth.
                assert get_current_tenant() is None, (
                    f"tenant context leaked between cleanup iterations: got {get_current_tenant()!r}, expected None"
                )
                async with tenant_context(tenant_name):
                    try:
                        await cache.cleanup_expired()
                    except Exception:
                        logger.error(f"Expired cache cleanup error for tenant {tenant_name}", exc_info=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Expired cache cleanup error", exc_info=True)


async def _run_scheduled_job_worker() -> None:
    """Poll for due scheduled jobs across all known tenants concurrently."""
    from framework.database.connection import tenant_context
    from framework.workers.scheduled_job_handlers import register_all_handlers
    from framework.workers.scheduled_job_worker import POLL_TENANT_TIMEOUT_SECONDS, poll_tenant

    register_all_handlers()
    POLL_INTERVAL = 60
    sem = asyncio.Semaphore(_WORKER_CONCURRENCY)

    while True:
        try:
            tenant_names = _get_all_tenant_names()

            # See ``_run_batch_worker`` — each gather task gets its own
            # context copy, so cross-sibling tenant leakage is structurally
            # impossible and a ``get_current_tenant() is None`` assert here
            # would be dead code.
            async def _poll_tenant(name: str) -> None:
                async with sem, tenant_context(name):
                    try:
                        await asyncio.wait_for(poll_tenant(name), timeout=POLL_TENANT_TIMEOUT_SECONDS)
                    except asyncio.TimeoutError:
                        logger.warning(f"Scheduled job worker poll timed out for tenant {name}")
                    except Exception:
                        logger.error(f"Scheduled job worker poll failed for tenant {name}", exc_info=True)

            await asyncio.gather(*[_poll_tenant(t) for t in sorted(tenant_names)])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Scheduled job worker poll error", exc_info=True)

        await asyncio.sleep(POLL_INTERVAL)


async def _run_outbox_worker() -> None:
    """Drain persistence_outbox rows across all known tenants concurrently.

    Productive passes continue draining. Empty/error passes idle for ten seconds.
    Bound both tenant task count and per-tenant time so one slow tenant cannot
    starve other tenants or strand newly committed projections behind a timer.
    """
    from framework.services.outbox_service import OutboxQueue
    from framework.workers.outbox_worker import IDLE_POLL_SECONDS, poll_tenant

    PER_TENANT_TIMEOUT = 30

    while True:
        processed = 0
        try:
            tenant_names = sorted(_get_all_tenant_names())

            async def _poll_one(name: str) -> int:
                try:
                    return await asyncio.wait_for(
                        poll_tenant(name, queue=OutboxQueue.GENERAL), timeout=PER_TENANT_TIMEOUT
                    )
                except asyncio.TimeoutError:
                    logger.warning(f"Outbox worker poll timed out for tenant {name}")
                except Exception:
                    logger.error(f"Outbox worker poll failed for tenant {name}", exc_info=True)
                return 0

            for start in range(0, len(tenant_names), _WORKER_CONCURRENCY):
                processed += sum(
                    await asyncio.gather(*(_poll_one(t) for t in tenant_names[start : start + _WORKER_CONCURRENCY]))
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Outbox worker poll error", exc_info=True)

        await asyncio.sleep(0 if processed else IDLE_POLL_SECONDS)


async def _run_conversation_run_reaper() -> None:
    """Terminalise abandoned conversation runs across all known tenants.

    Shape mirrors ``_run_outbox_worker``. The poll interval is deliberately
    coarse: the staleness window is measured in minutes, so a sweep that lags
    it by a minute costs nothing, while a tight loop would spend queries on a
    table that is empty of stale rows on a healthy deployment.
    """
    from framework.agent_mcp.run_service import maintain_runs
    from framework.database.connection import tenant_context
    from framework.workers.conversation_run_reaper import poll_tenant

    POLL_INTERVAL = 60
    PER_TENANT_TIMEOUT = 30
    sem = asyncio.Semaphore(_WORKER_CONCURRENCY)

    while True:
        try:
            tenant_names = _get_all_tenant_names()

            async def _poll_one(name: str) -> None:
                async with sem, tenant_context(name):
                    try:
                        await asyncio.wait_for(poll_tenant(name), timeout=PER_TENANT_TIMEOUT)
                        expired, deleted = await asyncio.wait_for(maintain_runs(), timeout=PER_TENANT_TIMEOUT)
                        if expired or deleted:
                            logger.info(
                                "Agent MCP run maintenance completed",
                                event="agent_mcp.runs.maintained",
                                data={"tenant": name, "expired": expired, "deleted": deleted},
                            )
                    except asyncio.TimeoutError:
                        logger.warning(f"Conversation run reaper timed out for tenant {name}")
                    except Exception:
                        logger.error(f"Conversation run reaper failed for tenant {name}", exc_info=True)

            if tenant_names:
                await asyncio.gather(*[_poll_one(t) for t in sorted(tenant_names)])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Conversation run reaper poll error", exc_info=True)

        await asyncio.sleep(POLL_INTERVAL)


async def _run_mcp_token_refresh_worker() -> None:
    """Proactively refresh expiring MCP OAuth credentials across all tenants.

    Shape mirrors ``_run_outbox_worker`` — one asyncio task per replica that
    iterates initialised tenants concurrently (semaphore-bounded), each within a
    bounded time budget so one slow tenant can't starve the rest. The single-
    flight refresh lock makes this safe alongside request-path refreshes.
    """
    from config.settings import MCP_TOKEN_REFRESH_WORKER_INTERVAL_SECONDS
    from framework.workers.mcp_token_refresh_worker import poll_tenant

    POLL_INTERVAL = MCP_TOKEN_REFRESH_WORKER_INTERVAL_SECONDS
    PER_TENANT_TIMEOUT = 60
    sem = asyncio.Semaphore(_WORKER_CONCURRENCY)

    while True:
        try:
            tenant_names = _get_all_tenant_names()

            async def _poll_one(name: str) -> None:
                async with sem:
                    try:
                        await asyncio.wait_for(poll_tenant(name), timeout=PER_TENANT_TIMEOUT)
                    except asyncio.TimeoutError:
                        logger.warning(f"MCP token refresh worker poll timed out for tenant {name}")
                    except Exception:
                        logger.error(f"MCP token refresh worker poll failed for tenant {name}", exc_info=True)

            if tenant_names:
                await asyncio.gather(*[_poll_one(t) for t in sorted(tenant_names)])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("MCP token refresh worker poll error", exc_info=True)

        await asyncio.sleep(POLL_INTERVAL)


async def _run_mcp_projection_refresh_worker() -> None:
    """Refresh stale per-user MCP projections across initialized tenants."""
    from config.settings import MCP_TOOL_PROJECTION_REFRESH_WORKER_INTERVAL_SECONDS
    from framework.workers.mcp_projection_refresh_worker import poll_tenant

    poll_interval = MCP_TOOL_PROJECTION_REFRESH_WORKER_INTERVAL_SECONDS
    per_tenant_timeout = 120
    semaphore = asyncio.Semaphore(_WORKER_CONCURRENCY)

    while True:
        try:
            tenant_names = _get_all_tenant_names()

            async def poll_one(name: str) -> None:
                async with semaphore:
                    try:
                        await asyncio.wait_for(poll_tenant(name), timeout=per_tenant_timeout)
                    except asyncio.TimeoutError:
                        logger.warning(f"MCP projection refresh worker poll timed out for tenant {name}")
                    except Exception:
                        logger.error(f"MCP projection refresh worker poll failed for tenant {name}", exc_info=True)

            if tenant_names:
                await asyncio.gather(*(poll_one(name) for name in sorted(tenant_names)))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("MCP projection refresh worker poll error", exc_info=True)

        await asyncio.sleep(poll_interval)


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
                    f"Error cleaning up service '{service_name}': {service_error}",
                    exc_info=True,
                )

        ServiceRegistry.clear()
        logger.debug("Service cleanup completed")
    except Exception as e:
        logger.error(f"Error cleaning up services: {e}", exc_info=True)
