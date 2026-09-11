import asyncio
import contextlib
from contextlib import asynccontextmanager
import os

from fastapi import FastAPI

from config import settings as config_settings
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
    return any(os.getenv(name, "").strip() for name in ("TENANT", "TENANT_NAMES", "TENANT_DATABASES"))


def resolve_worker_mode() -> str:
    """Return the validated process role for this replica.

    Local development keeps the historical ``both`` default so a single
    process serves HTTP and drains background work. Every non-local
    environment must choose a role explicitly: defaulting to ``both`` would
    duplicate every worker loop across API replicas, while defaulting to
    ``web`` would silently strand background work in single-replica installs.
    """
    configured_worker_mode = os.getenv("WORKER_MODE")
    if configured_worker_mode is None or not configured_worker_mode.strip():
        environment = settings.ENVIRONMENT.strip().lower()
        if environment in LOCAL_DEVELOPMENT_ENVIRONMENTS:
            return "both"
        raise RuntimeError(
            f"WORKER_MODE must be explicitly set to one of: web, worker, both "
            f"when ENVIRONMENT={settings.ENVIRONMENT!r}; omission defaults to both only in local development"
        )

    worker_mode = configured_worker_mode.strip().lower()
    if worker_mode not in {"web", "worker", "both"}:
        raise RuntimeError("WORKER_MODE must be one of: web, worker, both")
    return worker_mode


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


def _validate_control_database_configured() -> None:
    """Require the installation-wide accounting authority outside local development."""
    if settings.ENVIRONMENT.strip().lower() in LOCAL_DEVELOPMENT_ENVIRONMENTS:
        return
    if config_settings.AGENTFLOW_CONTROL_DATABASE_URL:
        return
    raise RuntimeError(
        "AGENTFLOW_CONTROL_DATABASE_URL is required outside local development so every "
        "AgentFlow deployment has durable model-catalog and AgentFlow execution spend state"
    )


def _enable_llmobs() -> None:
    """Enable Datadog LLM Observability if configured."""
    if os.environ.get("DD_LLMOBS_ENABLED", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return
    try:
        from ddtrace.llmobs import LLMObs

        ml_app = os.environ.get("DD_LLMOBS_ML_APP") or os.environ.get("DD_SERVICE") or "agentflow"
        LLMObs.enable(ml_app=ml_app)
        logger.info(f"Datadog LLM Observability enabled (ml_app={ml_app})")
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        logger.warning(
            "Failed to enable Datadog LLM Observability",
            event="llmobs.enable_failed",
            data={"error_type": type(error).__name__},
            exc_info=True,
        )


async def _initialize_model_catalog_readiness() -> None:
    """Load a usable catalog before a configured global store can serve traffic."""
    from framework.llm.model_catalog import get_model_catalog_service
    from framework.llm.model_catalog_store import database_catalog_persistence_configured
    from framework.llm.model_registry import is_model_catalog_ready, set_model_catalog_ready

    service = get_model_catalog_service()

    def active_snapshot_id() -> str | None:
        value = service.active_snapshot_id
        return value if isinstance(value, str) and value else None

    async def bootstrap_catalog() -> None:
        try:
            await service.refresh()
        except Exception:  # noqa: BLE001 - the code-owned catalog is the startup fallback
            if not is_model_catalog_ready():
                raise
            logger.warning(
                "Dynamic model catalog refresh failed; serving the static code-owned catalog",
                event="model_catalog.startup_static_fallback",
                exc_info=True,
            )
            return
        if active_snapshot_id() is None:
            if not is_model_catalog_ready():
                raise RuntimeError("Initial model catalog refresh completed without activating a validated snapshot")
            logger.warning(
                "Dynamic model catalog refresh produced no active snapshot; serving the static code-owned catalog",
                event="model_catalog.startup_static_fallback",
            )

    set_model_catalog_ready(False)
    try:
        loaded = await service.load_persisted_snapshot_from_database()
    except Exception as exc:  # noqa: BLE001 - startup must classify every store failure
        if active_snapshot_id() is not None:
            set_model_catalog_ready(True)
            logger.warning(
                "Configured model catalog database could not be loaded; serving the active validated snapshot",
                event="model_catalog.startup_degraded",
                data={"active_snapshot_id": active_snapshot_id()},
                exc_info=True,
            )
            return
        if service.load_persisted_snapshot() and active_snapshot_id() is not None:
            logger.warning(
                "Configured model catalog database could not be loaded; serving a validated local snapshot",
                event="model_catalog.startup_degraded",
                data={"active_snapshot_id": active_snapshot_id()},
                exc_info=True,
            )
            return
        if database_catalog_persistence_configured():
            from framework.control_database import health_check_control_database

            if await health_check_control_database():
                await bootstrap_catalog()
                return
            if not is_model_catalog_ready():
                raise RuntimeError(
                    "Configured model catalog database is unavailable and no validated catalog snapshot can be served"
                ) from exc
            logger.warning(
                "Configured model catalog database is unavailable; serving the static code-owned catalog",
                event="model_catalog.startup_static_fallback",
                exc_info=True,
            )
            return
        logger.warning(
            "Persisted model catalog snapshot load failed unexpectedly; serving static candidates until refresh",
            event="model_catalog.snapshot_load_unexpected_error",
            exc_info=True,
        )
        return

    if loaded and active_snapshot_id() is not None:
        return
    database_configured = database_catalog_persistence_configured()
    if active_snapshot_id() is not None:
        set_model_catalog_ready(True)
        if database_configured:
            logger.warning(
                "Configured model catalog database has no usable head; serving the active validated snapshot",
                event="model_catalog.startup_degraded",
                data={"active_snapshot_id": active_snapshot_id()},
            )
        return
    if not database_configured:
        return
    if service.load_persisted_snapshot() and active_snapshot_id() is not None:
        logger.warning(
            "Configured model catalog database has no usable head; serving a validated local snapshot",
            event="model_catalog.startup_degraded",
            data={"active_snapshot_id": active_snapshot_id()},
        )
        return
    await bootstrap_catalog()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown events."""
    logger.info("Starting application initialization...")

    # Resolve the process role before initializing shared services or starting
    # any asynchronous work. A deployment configuration error must fail before
    # this replica can produce side effects.
    worker_mode = resolve_worker_mode()
    _validate_control_database_configured()
    app.state.worker_mode = worker_mode
    logger.info(
        f"Application process role resolved (WORKER_MODE={worker_mode})",
        event="application.process_role.resolved",
        data={"worker_mode": worker_mode, "background_workers_enabled": worker_mode in {"worker", "both"}},
    )
    _report_budget_enforcement_unconfigured()
    _enable_llmobs()

    # Persisted snapshots may contain extension-contributed model facts. Load
    # configured extension registrations before validating or restoring them;
    # Application.startup repeats this idempotently for non-ASGI callers.
    from framework.extensions import load_configured_extensions

    load_configured_extensions()
    await _initialize_model_catalog_readiness()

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

    mount_extension_api_routers(app)

    # Prewarm provider connections so the first real user request doesn't
    # pay the TCP+TLS handshake. Fire-and-forget with an internal timeout
    # budget — slow/unreachable providers must not block startup.
    app.state.prewarm_task = asyncio.create_task(_prewarm_llm_providers())

    # Store application instance globally for cleanup
    app.state.application = application

    # Set the database-backed registry for endpoints
    from app.endpoints.shared import set_agent_registry

    set_agent_registry(application.registry)

    if not application.main_agent:
        logger.info("Application initialized (no pre-warmed tenant - lazy loading enabled)")

    # WORKER_MODE controls which background tasks run in this process:
    #   "web"    — HTTP only, no background workers
    #   "both"   — HTTP serving + background workers
    #   "worker" — background workers only (still serves /health for probes)
    if worker_mode in ("both", "worker"):
        await _initialize_worker_tenant_names()

    app.state.worker_tasks = []

    # The catalog was loaded before application initialization so a configured
    # but unusable global store cannot expose a healthy HTTP surface.
    from config.settings import MODEL_CATALOG_AUTO_REFRESH
    from framework.llm.model_catalog_store import database_catalog_persistence_configured
    from framework.llm.model_registry import set_initial_catalog_refresh_complete, set_model_catalog_ready

    if MODEL_CATALOG_AUTO_REFRESH:
        from framework.llm.model_catalog import get_model_catalog_service

        set_model_catalog_ready(False)
        set_initial_catalog_refresh_complete(False)
        try:
            get_model_catalog_service().load_persisted_snapshot()
        except Exception:  # noqa: BLE001
            logger.warning(
                "Persisted model catalog snapshot load failed unexpectedly; serving static candidates until refresh",
                event="model_catalog.snapshot_load_unexpected_error",
                exc_info=True,
            )
        app.state.worker_tasks.append(asyncio.create_task(_run_model_catalog_refresh()))
        logger.info("Model catalog refresh task started")
    else:
        from framework.llm.model_catalog import get_model_catalog_service

        catalog_ready = get_model_catalog_service().active_snapshot_id is not None
        set_model_catalog_ready(catalog_ready)
        set_initial_catalog_refresh_complete(True)
        if catalog_ready:
            logger.info("Model catalog auto-refresh disabled; serving the restored validated snapshot")
        else:
            logger.info("Model catalog auto-refresh disabled; serving static code-owned candidates")

    if database_catalog_persistence_configured():
        app.state.worker_tasks.append(asyncio.create_task(_run_model_catalog_replica_sync()))
        logger.info("Model catalog replica synchronization task started")

    if worker_mode in ("both", "worker"):
        app.state.worker_tasks.append(asyncio.create_task(_run_worker_tenant_discovery()))
        logger.info("Worker tenant discovery refresh started")

        app.state.worker_tasks.append(asyncio.create_task(_run_batch_worker()))
        logger.info("Background batch worker started")

        app.state.worker_tasks.append(asyncio.create_task(_run_stale_calls_cleanup()))
        logger.info("Stale calls cleanup task started")

        app.state.worker_tasks.append(asyncio.create_task(_run_approval_cleanup()))
        logger.info("Approval cleanup task started")

        app.state.worker_tasks.append(asyncio.create_task(_run_expired_cache_cleanup()))
        logger.info("Expired cache cleanup task started")

        app.state.worker_tasks.append(asyncio.create_task(_run_scheduled_job_worker()))
        logger.info("Scheduled job worker started")

        if REDIS_URL:
            from framework.workers.funder_recovery_worker import run_funder_recovery_worker

            app.state.worker_tasks.append(
                asyncio.create_task(run_funder_recovery_worker(REDIS_URL, _get_all_tenant_names))
            )
            logger.info(
                "Dedicated funder recovery scheduled lane started; admission activation is configured separately"
            )

        app.state.worker_tasks.append(asyncio.create_task(_run_outbox_worker()))
        logger.info("Persistence outbox worker started")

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
                "MCP user tool projection refresh worker disabled (MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED=false)"
            )
    else:
        logger.info(f"Background workers disabled (WORKER_MODE={worker_mode})")

    logger.info(f"Application startup complete (WORKER_MODE={worker_mode})")

    try:
        from framework.budget.funder_runtime import start_funder_runtime

        await start_funder_runtime()
        yield
    finally:
        logger.info("Starting application shutdown cleanup...")

        # Reject new SSE streams immediately so the load balancer routes
        # them to a healthy replica. In-flight streams continue through the
        # drain window below — this flag only gates ``try_acquire_sse_slot``.
        from framework.utils.sse import mark_sse_shutting_down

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
            from framework.llm.litellm_service import close_litellm_request_cache, close_llm_counter_redis

            await close_funder_runtime()
            await close_litellm_request_cache()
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

        try:
            from framework.llm.model_catalog_store import close_model_catalog_store

            await close_model_catalog_store()
        except Exception as catalog_close_error:  # noqa: BLE001 — shutdown must not raise
            logger.error(
                f"Error closing model catalog database connection: {catalog_close_error}",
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
        from framework.llm.http_client import prewarm_provider_connections

        await prewarm_provider_connections()
    except Exception:  # noqa: BLE001 — prewarm is best-effort, never fatal
        logger.debug("Provider connection prewarm failed", exc_info=True)


async def _close_shared_http_client() -> None:
    """Close shared httpx clients at shutdown."""
    try:
        from framework.llm.http_client import close_shared_http_client

        await close_shared_http_client()
    except Exception as e:  # noqa: BLE001 — shutdown path must not raise
        logger.debug(f"Error closing shared LiteLLM HTTP client: {e}")
    try:
        from tools.research.search_web import close_perplexity_http_clients

        await close_perplexity_http_clients()
    except Exception as e:  # noqa: BLE001 — shutdown path must not raise
        logger.debug(f"Error closing shared Perplexity HTTP client: {e}")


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

    from framework.bootstrap.startup import _database_configured

    if not _explicit_worker_tenant_configured() and not _database_configured():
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


_WORKER_CONCURRENCY = int(os.getenv("WORKER_CONCURRENCY", "5"))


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


async def _run_model_catalog_refresh() -> None:
    """Periodically refresh the model-catalog overlay and live availability.

    A failed refresh retains the previous snapshot for diagnostics but gates
    catalog endpoints until LiteLLM is verified again; it must never kill the
    loop. Expected refresh failures are logged and metered inside ``refresh()``;
    anything else logs with traceback and emits a metric. The next interval
    retries. Each pass then alerts if the active snapshot has aged past its
    refresh budget, which pages operators without denying any model.
    """
    from config.settings import MODEL_CATALOG_REFRESH_INTERVAL_SECONDS
    from framework.llm.model_catalog import ModelCatalogRefreshError, get_model_catalog_service
    from framework.llm.model_registry import set_initial_catalog_refresh_complete
    from framework.observability.metrics import safe_increment

    service = get_model_catalog_service()
    first_refresh = True
    while True:
        try:
            await service.refresh()
        except asyncio.CancelledError:
            raise
        except ModelCatalogRefreshError:
            # Already logged and metered inside refresh(); the next interval retries.
            pass
        except Exception:
            logger.error("Model catalog refresh failed unexpectedly; retaining the committed catalog", exc_info=True)
            safe_increment("model_catalog.refresh_loop_error")
        finally:
            if first_refresh:
                set_initial_catalog_refresh_complete(True)
                first_refresh = False
        service.check_snapshot_age()
        await asyncio.sleep(MODEL_CATALOG_REFRESH_INTERVAL_SECONDS)


async def _run_model_catalog_replica_sync() -> None:
    """Bound cross-replica catalog drift by polling the dedicated shared store."""
    from config.settings import MODEL_CATALOG_REPLICA_SYNC_INTERVAL_SECONDS
    from framework.llm.model_catalog import get_model_catalog_service

    service = get_model_catalog_service()
    while True:
        try:
            await asyncio.sleep(MODEL_CATALOG_REPLICA_SYNC_INTERVAL_SECONDS)
            await service.load_persisted_snapshot_from_database()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Model catalog replica synchronization failed; the next interval will retry",
                event="model_catalog.replica_sync_failed",
                exc_info=True,
            )


async def _run_stale_calls_cleanup() -> None:
    """Periodically clean up stale entries in ACTIVE_CALLS."""
    from framework.cancellation import cleanup_stale_calls

    CLEANUP_INTERVAL = 300  # 5 minutes

    while True:
        try:
            await asyncio.sleep(CLEANUP_INTERVAL)
            await cleanup_stale_calls()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Stale calls cleanup error", exc_info=True)


async def _run_approval_cleanup() -> None:
    """Periodically terminalize expired approvals and safe single-worker orphans."""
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
                        if expired or orphaned:
                            logger.info(
                                f"Approval cleanup for tenant {tenant_name}: expired={expired}, orphaned={orphaned}"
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

    Short poll interval (10s) because outbox rows represent writes a user
    has already observed — leaving them pending too long means the next
    LLM turn's history rebuild could see a gap. Tightly bounded per-tenant
    time budget so one slow tenant can't starve the rest.
    """
    from app.slack_http_dispatcher import register_app_slack_turn_handler_factory
    from framework.workers.outbox_worker import poll_tenant

    register_app_slack_turn_handler_factory()

    POLL_INTERVAL = 10
    PER_TENANT_TIMEOUT = 30
    sem = asyncio.Semaphore(_WORKER_CONCURRENCY)

    while True:
        try:
            tenant_names = _get_all_tenant_names()

            async def _poll_one(name: str) -> None:
                async with sem:
                    try:
                        await asyncio.wait_for(poll_tenant(name), timeout=PER_TENANT_TIMEOUT)
                    except asyncio.TimeoutError:
                        logger.warning(f"Outbox worker poll timed out for tenant {name}")
                    except Exception:
                        logger.error(f"Outbox worker poll failed for tenant {name}", exc_info=True)

            if tenant_names:
                await asyncio.gather(*[_poll_one(t) for t in sorted(tenant_names)])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Outbox worker poll error", exc_info=True)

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
