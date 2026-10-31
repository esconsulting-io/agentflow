"""KB delete lifecycle — single source of truth for the multi-step teardown
shared by the API endpoint, the test fixtures, and the cleanup script.

Handles, in this order:

1. Registry: ``kb_registry.unregister``.
2. Database: drops ``kb_documents`` chunks, ``agent_knowledge_bases`` and
   ``scoped_resource_bindings`` rows, revokes affected runtime snapshots, and
   deletes the ``knowledge_bases`` row in one transaction so partial access
   control state never persists.
3. S3: deletes per-KB objects (unverified when there's no tenant context).
4. Local filesystem: ``cleanup_kb_data`` removes UUID-keyed staging and, when
   explicitly requested, ``cleanup_legacy_kb_source_paths`` removes tracked
   legacy name-keyed files without recursively deleting shared directories.
5. Prompt block cache: invalidates the tenant's cached blocks (no-op when
   there's no tenant context).

S3, filesystem, and cache steps are best-effort: a failure in any one
logs a warning and continues so callers still benefit from the steps
that did succeed. The DB block is the load-bearing one — its failure
propagates so the caller knows the row may still exist.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from botocore.exceptions import NoCredentialsError
import sqlalchemy as sa

from framework.database.connection import get_current_tenant, get_database
from framework.database.migration_models import KnowledgeBaseModel, ScopedResourceBindingModel
from framework.knowledge import kb_registry
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.plugins.contracts import ScopeRef
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.services.agent_tool_requirements import sync_agent_tool_requirements
from framework.services.execution_guard import RESOURCE_DEPENDENCY_EDIT_LOCK, acquire_locks, agent_lock_key
from framework.utils.file_utils import cleanup_kb_data, cleanup_legacy_kb_source_paths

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


async def _delete_kb_database_state(kb_id: str, kb_name: str) -> tuple[dict[str, Any] | None, ResourceCleanupOutcome]:
    """Remove KB ownership and its managed capabilities in one transaction."""
    db = await get_database()
    async with db.async_session_factory() as session:
        await acquire_locks(session, [RESOURCE_DEPENDENCY_EDIT_LOCK])
        persisted_config = (
            await session.execute(
                sa.select(KnowledgeBaseModel.config).where(KnowledgeBaseModel.id == kb_id).with_for_update()
            )
        ).scalar_one_or_none()
        agent_ids = list(
            (
                await session.execute(
                    sa.text(
                        "SELECT r.agent_id FROM agent_knowledge_bases r JOIN agents a ON a.id = r.agent_id "
                        "WHERE r.knowledge_base_id = CAST(:id AS uuid) "
                        "AND r.is_active = true AND a.is_active = true ORDER BY r.agent_id"
                    ),
                    {"id": kb_id},
                )
            ).scalars()
        )
        await acquire_locks(session, [agent_lock_key(agent_id) for agent_id in agent_ids])
        binding_rows = (
            await session.execute(
                sa.delete(ScopedResourceBindingModel)
                .where(
                    sa.func.replace(sa.func.lower(ScopedResourceBindingModel.resource_type), "-", "_")
                    == "knowledge_base",
                    ScopedResourceBindingModel.resource_id == kb_id,
                )
                .returning(
                    ScopedResourceBindingModel.provider,
                    ScopedResourceBindingModel.scope_type,
                    ScopedResourceBindingModel.scope_id,
                )
            )
        ).all()
        affected_scopes = {
            (row.provider, row.scope_type, row.scope_id): ScopeRef(
                provider=row.provider,
                scope_type=row.scope_type,
                scope_id=row.scope_id,
            )
            for row in binding_rows
        }
        from framework.execution.runtime_sessions import revoke_runtime_snapshots_for_scope_in_session

        for scope in affected_scopes.values():
            await revoke_runtime_snapshots_for_scope_in_session(
                session,
                provider=scope.provider,
                scope_type=scope.scope_type,
                scope_id=scope.scope_id,
            )
        await session.execute(sa.text("DELETE FROM kb_documents WHERE kb_id = :kb_id"), {"kb_id": kb_id})
        await session.execute(
            sa.text("DELETE FROM agent_knowledge_bases WHERE knowledge_base_id = CAST(:kb_id AS uuid)"),
            {"kb_id": kb_id},
        )
        await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_id))
        await sync_agent_tool_requirements(db, agent_ids=agent_ids, session=session)
        await session.commit()
        remaining = int(
            (
                await session.execute(
                    sa.text("SELECT count(*) FROM knowledge_bases WHERE id = CAST(:kb_id AS uuid)"),
                    {"kb_id": kb_id},
                )
            ).scalar_one()
        )
        outcome = ResourceCleanupOutcome("database", "absent" if remaining == 0 else "failed")
    logger.info(f"Deleted KB '{kb_name}' (ID: {kb_id}) from database")

    return persisted_config, outcome


async def delete_kb_resources_by_identity(
    *,
    kb_id: str,
    kb_name: str,
    include_legacy_uploads: bool = True,
) -> KBCleanupResult:
    """Tear down a persisted or provisional KB resource by stable identity.

    Provisional ingestions are intentionally inactive and therefore cannot be
    hydrated through the normal KB lookup path. Identity-based cleanup keeps
    those unpublished rows on the same canonical teardown path as published
    knowledge bases.
    """
    outcomes: list[ResourceCleanupOutcome] = []
    kb_registry.unregister(kb_id=kb_id, kb_name=kb_name)
    outcomes.append(ResourceCleanupOutcome("registry", "absent"))

    persisted_config, database_outcome = await _delete_kb_database_state(kb_id, kb_name)
    outcomes.append(database_outcome)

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
        if not tenant:
            raise RuntimeError("tenant_unavailable")
        await cleanup_kb_data(tenant=tenant, kb_id=kb_id)
        source_paths = persisted_config.get("source_paths", []) if isinstance(persisted_config, dict) else []
        legacy_verified = (
            cleanup_legacy_kb_source_paths(
                kb_name=kb_name,
                source_paths=source_paths if isinstance(source_paths, list) else [],
            )
            if include_legacy_uploads
            else True
        )
        outcomes.append(
            ResourceCleanupOutcome(
                "filesystem",
                "absent" if legacy_verified else "failed",
                None if legacy_verified else "legacy_residuals_require_operator_cleanup",
            )
        )
    except (OSError, RuntimeError, ValueError) as e:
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
