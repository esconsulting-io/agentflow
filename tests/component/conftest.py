# Component Test Configuration
"""
Configuration for component tests.

Component tests focus on testing individual components in isolation
with minimal external dependencies.
"""

import pytest

# Apply component test markers to all tests in this directory
pytestmark = [pytest.mark.component, pytest.mark.medium]


@pytest.fixture(autouse=True)
def _set_test_tenant():
    """Set tenant context and reset DB singletons for all component tests.

    KnowledgeBase operations require a tenant for DB scoping and S3 bucket naming.
    Also resets cached DB instances between tests to prevent event loop conflicts
    (asyncpg pools bind to a specific event loop and become stale across tests).
    """
    from framework.database.connection import set_current_tenant

    set_current_tenant("syncly")
    yield
    set_current_tenant(None)

    # Reset cached DB instances so next test gets a fresh pool on its event loop
    from framework.database import connection as db_conn

    db_conn._tenant_database_instances.clear()

    # Clear KB registry to prevent state leaking between tests
    from framework.knowledge import kb_registry

    kb_registry.clear()


@pytest.fixture
async def clean_test_kbs():
    """Delete any test KBs from the database after the test.

    Collects KB IDs created during the test and removes them from both
    the in-memory registry and the database. Use when tests call
    kb.initialize() or kb.save_to_database().
    """
    created_ids: list[str] = []
    yield created_ids
    # Cleanup: remove from DB
    if created_ids:
        try:
            import sqlalchemy as sa

            from framework.database.connection import get_database
            from framework.database.migration_models import KBDocumentModel, KnowledgeBaseModel

            db = await get_database()
            async with db.async_session_factory() as session:
                for kb_id in created_ids:
                    import uuid

                    try:
                        uid = uuid.UUID(str(kb_id))
                    except ValueError:
                        continue
                    await session.execute(sa.delete(KBDocumentModel).where(KBDocumentModel.kb_id == uid))
                    await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == uid))
                await session.commit()
        except (ConnectionError, TimeoutError):
            pass  # Best-effort cleanup
    # Cleanup: clear in-memory registry
    from framework.knowledge import kb_registry

    kb_registry.clear()


@pytest.fixture(autouse=True)
async def _cleanup_test_kbs_after_each():
    """Auto-cleanup: delete any KBs created during this test.

    Snapshots KB IDs before the test, then deletes any new ones after.
    This catches test KBs that weren't explicitly cleaned up.
    """
    import os

    if not os.environ.get("DATABASE_URL"):
        yield
        return

    from framework.database.connection import get_database, set_current_tenant

    set_current_tenant("syncly")

    import sqlalchemy as sa

    from framework.database.migration_models import KBDocumentModel, KnowledgeBaseModel

    ids_before: set | None = None
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(sa.select(KnowledgeBaseModel.id))
            ids_before = {row[0] for row in result.all()}
    except (RuntimeError, OSError, ConnectionError, sa.exc.OperationalError, sa.exc.ProgrammingError):
        pass

    yield

    if ids_before is None:
        return
    try:
        set_current_tenant("syncly")
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(sa.select(KnowledgeBaseModel.id))
            ids_after = {row[0] for row in result.all()}

            new_ids = ids_after - ids_before
            if new_ids:
                for kb_id in new_ids:
                    await session.execute(sa.delete(KBDocumentModel).where(KBDocumentModel.kb_id == kb_id))
                    await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_id))
                await session.commit()
    except (RuntimeError, OSError, ConnectionError, sa.exc.OperationalError, sa.exc.ProgrammingError):
        pass


@pytest.fixture(scope="session")
def component_test_config():
    """Configuration for component tests."""
    return {
        "test_timeout": 30,
        "mock_external_services": True,
        "log_level": "INFO",
    }


@pytest.fixture
def component_agent():
    """Create a basic agent for component testing."""
    from framework.agents.agent import Agent

    return Agent(
        name="TestComponentAgent",
        description="Agent for component testing",
        enable_retrieval=False,
        enable_planning=False,
    )


@pytest.fixture
def component_knowledge_base():
    """Create a basic knowledge base for component testing."""
    from framework.knowledge.knowledge_base import KnowledgeBase

    return KnowledgeBase(
        name="TestComponentKB",
        description="KB for component testing",
        source_paths=[],
        tenant="syncly",
    )
