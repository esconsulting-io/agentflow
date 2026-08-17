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
    """Set tenant context for all component tests.

    KnowledgeBase operations require a tenant for DB scoping and S3 bucket naming.
    The repository-level async fixture owns database engine disposal so pools
    are closed before registry references are released.
    """
    from framework.database.connection import set_current_tenant

    set_current_tenant("syncly")
    yield
    set_current_tenant(None)

    # Clear KB registry to prevent state leaking between tests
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
