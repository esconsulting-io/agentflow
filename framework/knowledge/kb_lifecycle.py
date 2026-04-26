"""KB delete lifecycle — single source of truth for the multi-step teardown
shared by the API endpoint, the test fixtures, and the cleanup script.

Handles, in this order:

1. Registry: ``kb_registry.unregister``.
2. Database: drops ``kb_documents`` chunks, ``agent_knowledge_bases`` rows,
   and the ``knowledge_bases`` row in one transaction so a partial state
   never persists.
3. S3: deletes per-KB objects (no-op when there's no tenant context).
4. Local filesystem: ``cleanup_kb_data`` for any on-disk vector data.
5. Prompt block cache: invalidates the tenant's cached blocks (no-op when
   there's no tenant context).

S3, filesystem, and cache steps are best-effort: a failure in any one
logs a warning and continues so callers still benefit from the steps
that did succeed. The DB block is the load-bearing one — its failure
propagates so the caller knows the row may still exist.
"""

from __future__ import annotations

import sqlalchemy as sa

from framework.database.connection import get_current_tenant, get_database
from framework.database.migration_models import KnowledgeBaseModel
from framework.knowledge import kb_registry
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.utils.file_utils import cleanup_kb_data

logger = get_logger()


async def delete_kb_resources(kb: KnowledgeBase) -> None:
    """Tear down every resource owned by ``kb`` across registry, DB, S3, fs, and cache.

    Idempotent: safe to call on a partially-initialized KB whose DB rows
    weren't fully written. ``kb.id`` and ``kb.name`` are populated in
    ``KnowledgeBase.__init__`` so the cleanup queries are always well-formed.
    """
    kb_registry.unregister(kb_id=kb.id, kb_name=kb.name)

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM kb_documents WHERE kb_id = :kb_id"), {"kb_id": kb.id})
        await session.execute(
            sa.text("DELETE FROM agent_knowledge_bases WHERE knowledge_base_id = CAST(:kb_id AS uuid)"),
            {"kb_id": kb.id},
        )
        await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb.id))
        await session.commit()
    logger.info(f"Deleted KB '{kb.name}' (ID: {kb.id}) from database")

    tenant = get_current_tenant()
    if tenant:
        try:
            from framework.services.s3_service import get_s3_service

            deleted = await get_s3_service(tenant).delete_kb_files(kb.id)
            if deleted:
                logger.info(f"Deleted {deleted} S3 files for KB '{kb.id}'")
        except (ConnectionError, TimeoutError, OSError) as e:
            logger.warning(f"Could not delete S3 files for KB '{kb.id}': {e}")

    try:
        await cleanup_kb_data(kb.name)
    except (OSError, RuntimeError) as e:
        logger.warning(f"Could not clean up local kb_data for KB '{kb.name}': {e}")

    if tenant:
        invalidate_tenant_prompt_block_cache(tenant)
