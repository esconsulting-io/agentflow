"""Commit logical KB removal with a durable, independently retryable physical purge."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

import sqlalchemy as sa

from agentflow_core.agent_tool_requirements import sync_agent_tool_requirements
from agentflow_core.batch.kb_purge import process_kb_purge_job, request_purge_in_session
from agentflow_core.database.catalog_locks import RESOURCE_DEPENDENCY_EDIT_LOCK, acquire_locks, agent_lock_key
from agentflow_core.database.connection import get_database, require_resolved_tenant_name
from agentflow_core.database.migration_models import (
    KnowledgeBaseDeletion,
    KnowledgeBaseModel,
    ScopedResourceBindingModel,
)
from agentflow_core.execution.runtime_sessions import revoke_runtime_snapshots_for_scope_in_session
from agentflow_core.knowledge import kb_registry
from agentflow_core.knowledge.kb_identity import lock_kb_identity
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.prompts.block_registry import invalidate_tenant_prompt_block_cache
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()


@dataclass(frozen=True)
class ResourceCleanupOutcome:
    resource: str
    status: str
    detail: str | None = None


@dataclass(frozen=True)
class KBCleanupResult:
    outcomes: tuple[ResourceCleanupOutcome, ...]
    deletion_id: str

    @property
    def verified(self) -> bool:
        return all(outcome.status in {"deleted", "absent"} for outcome in self.outcomes)


async def _delete_kb_database_state(
    kb_id: str,
    kb_name: str,
    *,
    requested_by_user_id: str | None = None,
    include_legacy_uploads: bool = True,
    session: AsyncSession | None = None,
) -> str:
    """Remove KB ownership and its managed capabilities in one transaction."""
    db = await get_database()
    async with write_scope(db, session) as scoped:
        await acquire_locks(scoped, [RESOURCE_DEPENDENCY_EDIT_LOCK])

        await lock_kb_identity(scoped, kb_id)
        row = (
            await scoped.execute(
                sa.select(KnowledgeBaseModel.created_at, KnowledgeBaseModel.config)
                .where(KnowledgeBaseModel.id == kb_id)
                .with_for_update()
            )
        ).one_or_none()
        # User deletion is a hard delete plus purge, not an archive: archived_at only marks retired system KBs.
        deletion_id = await request_purge_in_session(
            scoped,
            kb_id=kb_id,
            kb_name=kb_name,
            kb_created_at=row.created_at if row is not None else None,
            config=row.config if row is not None else None,
            requested_by_user_id=requested_by_user_id,
            include_legacy_uploads=include_legacy_uploads,
        )
        agent_ids = list(
            (
                await scoped.execute(
                    sa.text(
                        "SELECT r.agent_id FROM agent_knowledge_bases r JOIN agents a ON a.id = r.agent_id "
                        "WHERE r.knowledge_base_id = CAST(:id AS uuid) "
                        "AND r.archived_at IS NULL ORDER BY r.agent_id"
                    ),
                    {"id": kb_id},
                )
            ).scalars()
        )
        await acquire_locks(scoped, [agent_lock_key(agent_id) for agent_id in agent_ids])
        binding_rows = (
            await scoped.execute(
                sa.delete(ScopedResourceBindingModel)
                .where(
                    ScopedResourceBindingModel.resource_type == "knowledge_base",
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

        for scope in affected_scopes.values():
            await revoke_runtime_snapshots_for_scope_in_session(
                scoped,
                provider=scope.provider,
                scope_type=scope.scope_type,
                scope_id=scope.scope_id,
            )
        await scoped.execute(sa.text("DELETE FROM kb_documents WHERE kb_id = :kb_id"), {"kb_id": kb_id})
        await scoped.execute(
            sa.text("DELETE FROM agent_knowledge_bases WHERE knowledge_base_id = CAST(:kb_id AS uuid)"),
            {"kb_id": kb_id},
        )
        await scoped.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_id))
        await sync_agent_tool_requirements(db, agent_ids=agent_ids, session=scoped)
    logger.info(
        "Committed logical KB deletion",
        event="kb_logical_deletion_committed",
        data={"kb_id": kb_id, "deletion_id": deletion_id},
    )
    return deletion_id


async def delete_kb_resources_by_identity(
    *,
    kb_id: str,
    kb_name: str,
    include_legacy_uploads: bool = True,
    requested_by_user_id: str | None = None,
    wait_for_purge: bool = True,
) -> KBCleanupResult:
    """Tear down a persisted or provisional KB resource by stable identity.

    Provisional ingestions are intentionally inactive and therefore cannot be
    hydrated through the normal KB lookup path. Identity-based cleanup keeps
    those unpublished rows on the same canonical teardown path as published
    knowledge bases.
    """

    tenant = require_resolved_tenant_name()
    deletion_id = await _delete_kb_database_state(
        kb_id, kb_name, requested_by_user_id=requested_by_user_id, include_legacy_uploads=include_legacy_uploads
    )
    kb_registry.unregister(kb_id=kb_id, kb_name=kb_name)
    invalidate_tenant_prompt_block_cache(tenant)
    complete = False
    if wait_for_purge:
        db = await get_database()
        async with session_scope(db, None) as session:
            receipt = await session.get(KnowledgeBaseDeletion, UUID(deletion_id))
            if receipt is None or receipt.job_id is None:
                raise RuntimeError("Committed KB deletion has no durable purge job")
            job_id = receipt.job_id
        await process_kb_purge_job(job_id=job_id, request_payload={"deletion_id": deletion_id}, tenant_id=tenant)
        async with session_scope(db, None) as session:
            receipt = await session.get(KnowledgeBaseDeletion, UUID(deletion_id))
            if receipt is None:
                raise RuntimeError("Committed KB deletion receipt is missing")
            complete = receipt.completed_at is not None
    return KBCleanupResult(
        (
            ResourceCleanupOutcome("database", "absent"),
            ResourceCleanupOutcome("physical_purge", "absent" if complete else "pending"),
            ResourceCleanupOutcome("registry", "absent"),
            ResourceCleanupOutcome("cache", "absent"),
        ),
        deletion_id,
    )


async def delete_kb_resources(
    kb: KnowledgeBase, *, requested_by_user_id: str | None = None, wait_for_purge: bool = True
) -> KBCleanupResult:
    return await delete_kb_resources_by_identity(
        kb_id=kb.id, kb_name=kb.name, requested_by_user_id=requested_by_user_id, wait_for_purge=wait_for_purge
    )
