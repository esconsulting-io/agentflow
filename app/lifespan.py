import asyncio
import os
from contextlib import asynccontextmanager

import sqlalchemy as sa
from fastapi import FastAPI

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry

logger = get_logger()

_batch_worker_task: asyncio.Task | None = None
_stale_calls_cleanup_task: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown events."""
    logger.info("Starting application initialization...")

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

    # Pre-warm KBs only if a startup tenant is configured
    if application._startup_tenant:
        await _load_public_knowledge_bases_from_database()

    # Start in-process background batch worker
    global _batch_worker_task, _stale_calls_cleanup_task
    _batch_worker_task = asyncio.create_task(_run_batch_worker())
    logger.info("Background batch worker started")

    # Start periodic stale ACTIVE_CALLS cleanup
    _stale_calls_cleanup_task = asyncio.create_task(_run_stale_calls_cleanup())
    logger.info("Stale calls cleanup task started")

    logger.info("Application startup complete.")

    try:
        yield
    finally:
        logger.info("Starting application shutdown cleanup...")

        if _stale_calls_cleanup_task and not _stale_calls_cleanup_task.done():
            _stale_calls_cleanup_task.cancel()
            try:
                await _stale_calls_cleanup_task
            except asyncio.CancelledError:
                pass
            logger.info("Stale calls cleanup task stopped")

        if _batch_worker_task and not _batch_worker_task.done():
            _batch_worker_task.cancel()
            try:
                await _batch_worker_task
            except asyncio.CancelledError:
                pass
            logger.info("Background batch worker stopped")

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


async def _load_public_knowledge_bases_from_database() -> None:
    """Load active, public knowledge bases from the database into the in-memory registry."""
    logger.info("Loading knowledge bases from database...")

    try:
        from framework.database.connection import get_database
        from framework.database.migration_models import KnowledgeBaseModel

        db = await get_database()

        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.select(KnowledgeBaseModel).where(
                    sa.and_(
                        KnowledgeBaseModel.is_active,
                        KnowledgeBaseModel.is_public,
                    )
                )
            )
            kb_records = result.scalars().all()

        kb_success_count = 0
        kb_failure_count = 0

        for record in kb_records:
            try:
                kb = await KnowledgeBase.load_from_database(str(record.id))
                if kb:
                    await KnowledgeBase.register(kb, auto_initialize=False)
                    kb_success_count += 1
                    logger.info(f"Loaded KB '{kb.name}' from database (ID: {kb.id})")
            except Exception as e:
                logger.error(f"Failed to load KB '{record.name}' from database: {e}")
                kb_failure_count += 1

        logger.info(
            f"Knowledge base loading completed: {kb_success_count} loaded from database, {kb_failure_count} failed"
        )

    except Exception as e:
        logger.error(f"Failed to load knowledge bases from database: {e}", exc_info=True)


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
                    await worker.poll()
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
