import asyncio
from contextlib import asynccontextmanager

import sqlalchemy as sa
from fastapi import FastAPI

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry

logger = get_logger()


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
        logger.info(
            f"Database-backed registry contains {await application.registry.get_agent_count()} agents"
        )
    else:
        logger.info("Application initialized (no pre-warmed tenant — lazy loading enabled)")
    logger.info("Database-backed registry connected to endpoints")

    # Pre-warm KBs only if a startup tenant is configured
    if application._startup_tenant:
        await _load_public_knowledge_bases_from_database()

    logger.info("Application startup complete.")

    try:
        yield
    finally:
        logger.info("Starting application shutdown cleanup...")

        try:
            await application.shutdown()
            await _cleanup_knowledge_bases()
            await _cleanup_agents(application.registry)
            _cleanup_services()
            # Close DB connections
            try:
                from framework.database.connection import close_database

                await close_database()
            except Exception as db_close_error:
                logger.warning(f"Error closing database connections: {db_close_error}")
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
                        KnowledgeBaseModel.is_active == True,
                        KnowledgeBaseModel.is_public == True,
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
        all_kbs = KnowledgeBase.list()
        for kb in all_kbs:
            try:
                logger.debug(f"Cleaning up knowledge base: {kb.name}")
            except Exception as kb_error:
                logger.error(f"Error cleaning up knowledge base: {kb_error}", exc_info=True)

        KnowledgeBase.clear(global_clear=True)
        logger.debug("Knowledge base cleanup completed")
    except Exception as e:
        logger.error(f"Error cleaning up knowledge bases: {e}", exc_info=True)


async def _cleanup_agents(registry):
    """Clean up agent resources."""
    try:
        await registry.invalidate_cache()
        logger.debug("Agent registry cache cleared")
    except Exception as e:
        logger.error(f"Error cleaning up agents: {e}", exc_info=True)


def _cleanup_services():
    """Clean up service registry resources."""
    try:
        services = ServiceRegistry.all()
        for service_name, service in services.items():
            try:
                if hasattr(service, "cleanup"):
                    if asyncio.iscoroutinefunction(service.cleanup):
                        asyncio.create_task(service.cleanup())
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


