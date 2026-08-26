"""KB delete lifecycle — single source of truth for the multi-step teardown
shared by the API endpoint, the test fixtures, and the cleanup script.

Handles, in this order:

1. Registry: ``kb_registry.unregister``.
2. Database: drops ``kb_documents`` chunks, ``agent_knowledge_bases`` rows,
   and the ``knowledge_bases`` row in one transaction so a partial state
   never persists.
3. S3: deletes per-KB objects (unverified when there's no tenant context).
4. Local filesystem: ``cleanup_kb_data`` removes the KB's staged upload directory.
5. Prompt block cache: invalidates the tenant's cached blocks (no-op when
   there's no tenant context).

S3, filesystem, and cache steps are best-effort: a failure in any one
logs a warning and continues so callers still benefit from the steps
that did succeed. The DB block is the load-bearing one — its failure
propagates so the caller knows the row may still exist.
"""

from __future__ import annotations

from dataclasses import dataclass

from botocore.exceptions import NoCredentialsError
import sqlalchemy as sa

from framework.database.connection import get_current_tenant, get_database
from framework.database.migration_models import KnowledgeBaseModel
from framework.knowledge import kb_registry
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.utils.file_utils import cleanup_kb_data

logger = get_logger()


@dataclass(frozen=True)
class ResourceCleanupOutcome:
    resource: str
    status: str
    detail: str | None = None


@dataclass(frozen=True)
class KBCleanupResult:
    outcomes: tuple[ResourceCleanupOutcome, ...]

    @property
    def verified(self) -> bool:
        return all(outcome.status in {"deleted", "absent"} for outcome in self.outcomes)


async def delete_kb_resources_by_identity(*, kb_id: str, kb_name: str) -> KBCleanupResult:
    """Tear down a persisted or provisional KB resource by stable identity.

    Provisional ingestions are intentionally inactive and therefore cannot be
    hydrated through the normal KB lookup path. Identity-based cleanup keeps
    those unpublished rows on the same canonical teardown path as published
    knowledge bases.
    """
    outcomes: list[ResourceCleanupOutcome] = []
    kb_registry.unregister(kb_id=kb_id, kb_name=kb_name)
    outcomes.append(ResourceCleanupOutcome("registry", "absent"))

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text("DELETE FROM kb_documents WHERE kb_id = :kb_id"), {"kb_id": kb_id})
        await session.execute(
            sa.text("DELETE FROM agent_knowledge_bases WHERE knowledge_base_id = CAST(:kb_id AS uuid)"),
            {"kb_id": kb_id},
        )
        await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_id))
        await session.commit()
        remaining = int(
            (
                await session.execute(
                    sa.text("SELECT count(*) FROM knowledge_bases WHERE id = CAST(:kb_id AS uuid)"),
                    {"kb_id": kb_id},
                )
            ).scalar_one()
        )
        outcomes.append(ResourceCleanupOutcome("database", "absent" if remaining == 0 else "failed"))
    logger.info(f"Deleted KB '{kb_name}' (ID: {kb_id}) from database")

    tenant = get_current_tenant()
    if tenant:
        try:
            from framework.services.s3_service import get_s3_service

            deleted = await get_s3_service(tenant).delete_kb_files(kb_id)
            outcomes.append(ResourceCleanupOutcome("s3", "deleted" if deleted else "absent"))
            if deleted:
                logger.info(f"Deleted {deleted} S3 files for KB '{kb_id}'")
        except (ConnectionError, NoCredentialsError, TimeoutError, OSError) as e:
            logger.warning(f"Could not delete S3 files for KB '{kb_id}': {e}")
            outcomes.append(ResourceCleanupOutcome("s3", "failed", type(e).__name__))
    else:
        outcomes.append(ResourceCleanupOutcome("s3", "failed", "tenant_unavailable"))

    try:
        await cleanup_kb_data(kb_name)
        outcomes.append(ResourceCleanupOutcome("filesystem", "absent"))
    except (OSError, RuntimeError) as e:
        logger.warning(f"Could not clean up local kb_data for KB '{kb_name}': {e}")
        outcomes.append(ResourceCleanupOutcome("filesystem", "failed", type(e).__name__))

    if tenant:
        invalidate_tenant_prompt_block_cache(tenant)
    outcomes.append(ResourceCleanupOutcome("cache", "absent"))
    return KBCleanupResult(tuple(outcomes))


async def delete_kb_resources(kb: KnowledgeBase) -> KBCleanupResult:
    """Tear down every resource owned by ``kb`` across registry, DB, S3, fs, and cache.

    Idempotent: safe to call on a partially-initialized KB whose DB rows
    weren't fully written. ``kb.id`` and ``kb.name`` are populated in
    ``KnowledgeBase.__init__`` so the cleanup queries are always well-formed.
    """
    return await delete_kb_resources_by_identity(kb_id=kb.id, kb_name=kb.name)
