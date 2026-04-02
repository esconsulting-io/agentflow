import asyncio
import contextlib
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry

logger = get_logger()

_batch_worker_task: asyncio.Task | None = None
_stale_calls_cleanup_task: asyncio.Task | None = None
_expired_cache_cleanup_task: asyncio.Task | None = None
_scheduled_job_worker_task: asyncio.Task | None = None


def _enable_llmobs() -> None:
    """Enable Datadog LLM Observability if configured."""
    if os.environ.get("DD_LLMOBS_ENABLED", "").strip().lower() not in {"1", "true", "yes"}:
        return
    # ddtrace expects DD_API_KEY; our CI/CD injects DATADOG_API_KEY
    if not os.environ.get("DD_API_KEY") and os.environ.get("DATADOG_API_KEY"):
        os.environ["DD_API_KEY"] = os.environ["DATADOG_API_KEY"]
    try:
        from ddtrace.llmobs import LLMObs

        ml_app = os.environ.get("DD_LLMOBS_ML_APP") or os.environ.get("DD_SERVICE") or "agentflow"
        LLMObs.enable(ml_app=ml_app)
        logger.info("Datadog LLM Observability enabled (ml_app=%s)", ml_app)
    except Exception:
        logger.warning("Failed to enable Datadog LLM Observability", exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown events."""
    logger.info("Starting application initialization...")
    _enable_llmobs()

    # Initialize with new database-driven architecture
    from core.startup import initialize_application

    application = await initialize_application()

    # Store application instance globally for cleanup
    app.state.application = application

    # Set the database-backed registry for endpoints
    from app.endpoints.shared import set_agent_registry

    set_agent_registry(application.registry)

    if application.main_agent:
        logger.info(f"Application initialized with main agent: {application.main_agent.name}")
        logger.info(f"Database-backed registry contains {await application.registry.get_agent_count()} agents")
    else:
        logger.info("Application initialized (no pre-warmed tenant — lazy loading enabled)")
    logger.info("Database-backed registry connected to endpoints")

    # Start in-process background batch worker
    global _batch_worker_task, _stale_calls_cleanup_task, _expired_cache_cleanup_task, _scheduled_job_worker_task
    _batch_worker_task = asyncio.create_task(_run_batch_worker())
    logger.info("Background batch worker started")

    # Start periodic stale ACTIVE_CALLS cleanup
    _stale_calls_cleanup_task = asyncio.create_task(_run_stale_calls_cleanup())
    logger.info("Stale calls cleanup task started")

    # Start periodic expired cache cleanup
    _expired_cache_cleanup_task = asyncio.create_task(_run_expired_cache_cleanup())
    logger.info("Expired cache cleanup task started")

    _scheduled_job_worker_task = asyncio.create_task(_run_scheduled_job_worker())
    logger.info("Scheduled job worker started")

    logger.info("Application startup complete.")

    try:
        yield
    finally:
        logger.info("Starting application shutdown cleanup...")

        SHUTDOWN_TASK_TIMEOUT = 5  # seconds per task
        for task, name in [
            (_expired_cache_cleanup_task, "Expired cache cleanup"),
            (_stale_calls_cleanup_task, "Stale calls cleanup"),
            (_scheduled_job_worker_task, "Scheduled job worker"),
            (_batch_worker_task, "Background batch worker"),
        ]:
            if task and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                    await asyncio.wait_for(task, timeout=SHUTDOWN_TASK_TIMEOUT)
                logger.info(f"{name} task stopped")

        try:
            await application.shutdown()
            await _cleanup_knowledge_bases()
            # Note: application.shutdown() already invalidates the registry cache
            # and closes the database connection, so we don't repeat those here.
            await _cleanup_services()
            logger.info("Application shutdown cleanup complete.")
        except Exception as cleanup_error:
            logger.error(
                f"Error during shutdown cleanup: {cleanup_error}",
                exc_info=True,
            )


async def _cleanup_knowledge_bases():
    """Clean up knowledge base resources."""
    try:
        KnowledgeBase.clear(global_clear=True)
        logger.debug("Knowledge base cleanup completed")
    except Exception as e:
        logger.error(f"Error cleaning up knowledge bases: {e}", exc_info=True)


async def _run_batch_worker() -> None:
    """Poll queued background tasks across tenant databases active in this process."""
    from urllib.parse import urlparse

    from framework.database.connection import get_initialized_tenants, set_current_tenant
    from framework.workers.batch_worker import BatchJobWorker

    database_url = os.getenv("DATABASE_URL", "")
    default_tenant = (urlparse(database_url).path or "").lstrip("/") or os.getenv("TENANT")

    POLL_INTERVAL = 10
    workers: dict[str, BatchJobWorker] = {}
    warned_missing_tenants = False

    while True:
        try:
            tenant_names = set(get_initialized_tenants())
            if default_tenant:
                tenant_names.add(default_tenant)

            if not tenant_names:
                if not warned_missing_tenants:
                    logger.warning("Background batch worker has no tenant databases to poll yet")
                    warned_missing_tenants = True
            else:
                warned_missing_tenants = False
                for tenant_name in sorted(tenant_names):
                    set_current_tenant(tenant_name)
                    worker = workers.get(tenant_name)
                    if worker is None:
                        worker = BatchJobWorker(tenant=tenant_name)
                        workers[tenant_name] = worker
                    try:
                        await worker.poll()
                    except Exception:
                        logger.error("Batch worker poll failed for tenant %s", tenant_name, exc_info=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Batch worker poll error", exc_info=True)
        finally:
            set_current_tenant(None)

        await asyncio.sleep(POLL_INTERVAL)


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


async def _run_expired_cache_cleanup() -> None:
    """Periodically delete expired entries from the result cache."""
    from framework.tools.result_cache import get_result_cache

    CLEANUP_INTERVAL = 3600  # 1 hour
    cache = get_result_cache()

    while True:
        try:
            await asyncio.sleep(CLEANUP_INTERVAL)
            await cache.cleanup_expired()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Expired cache cleanup error", exc_info=True)


async def _run_scheduled_job_worker() -> None:
    """Poll for due scheduled jobs across all tenants."""
    from framework.database.connection import get_initialized_tenants, set_current_tenant
    from framework.workers.scheduled_job_handlers import register_all_handlers
    from framework.workers.scheduled_job_worker import poll_tenant

    register_all_handlers()
    POLL_INTERVAL = 60

    while True:
        try:
            tenant_names = set(get_initialized_tenants())
            for tenant_name in sorted(tenant_names):
                set_current_tenant(tenant_name)
                try:
                    await asyncio.wait_for(poll_tenant(tenant_name), timeout=120)
                except asyncio.TimeoutError:
                    logger.warning("Scheduled job worker poll timed out for tenant %s", tenant_name)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Scheduled job worker poll error", exc_info=True)
        finally:
            set_current_tenant(None)

        await asyncio.sleep(POLL_INTERVAL)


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
