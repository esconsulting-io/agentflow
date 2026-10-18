"""Execution-scoped KB owner/binding projection for framework consumers."""

from __future__ import annotations

from typing import Any
import uuid

import sqlalchemy as sa

from framework.context.tool_context import get_auth_principal, get_knowledge_base_scope
from framework.database.connection import get_database
from framework.database.migration_models import KnowledgeBaseModel
from framework.execution.scoped_runtime import (
    has_runtime_scope_context,
    runtime_effective_resources,
    runtime_resource_type_is_governed,
)
from framework.knowledge.scope_policy import (
    KnowledgeBaseScopeAuthority,
    KnowledgeBaseScopeProjection,
    owner_scope_from_columns,
    scope_refs_from_runtime_path,
    strict_knowledge_base_reads_enabled,
)
from framework.services.knowledge_base_assignments import (
    KnowledgeBaseAssignmentAuthorization,
    KnowledgeBaseAssignmentAuthorizer,
)


async def runtime_knowledge_base_assignment_authorizer() -> KnowledgeBaseAssignmentAuthorizer | None:
    """Keep unsaved compatibility work inside the ownerless legacy namespace."""
    projection = get_knowledge_base_scope()
    if projection is None:
        # Direct SDK/tool callers may carry the trusted signed principal without
        # an HTTP-created projection. Preserve that existing execution ceiling.
        principal = get_auth_principal()
        governed = runtime_resource_type_is_governed(principal, resource_type="knowledge_base")
        if has_runtime_scope_context(principal) or governed:
            path = scope_refs_from_runtime_path(getattr(principal, "runtime_scope_path", ()))
            projection = KnowledgeBaseScopeProjection(
                authority=KnowledgeBaseScopeAuthority(selected_path=path, deny_all=not path),
                effective_kb_ids=(
                    frozenset(runtime_effective_resources(principal).knowledge_bases or ()) if governed else None
                ),
                exact_projection=governed,
                runtime=True,
            )
    if projection is None and strict_knowledge_base_reads_enabled():

        async def deny_all(
            kb_ids: list[str],
            session: Any | None = None,
        ) -> KnowledgeBaseAssignmentAuthorization:
            del kb_ids, session
            return KnowledgeBaseAssignmentAuthorization(frozenset(), frozenset())

        return deny_all

    async def authorize(
        kb_ids: list[str],
        session: Any | None = None,
    ) -> KnowledgeBaseAssignmentAuthorization:
        if not kb_ids:
            return KnowledgeBaseAssignmentAuthorization(frozenset(), frozenset())

        async def project(active_session: Any) -> KnowledgeBaseAssignmentAuthorization:
            valid_ids: list[uuid.UUID] = []
            for kb_id in dict.fromkeys(kb_ids):
                try:
                    valid_ids.append(uuid.UUID(kb_id))
                except ValueError:
                    continue
            if not valid_ids:
                return KnowledgeBaseAssignmentAuthorization(frozenset(), frozenset())
            rows = await active_session.execute(
                sa.select(
                    KnowledgeBaseModel.id,
                    KnowledgeBaseModel.owner_provider,
                    KnowledgeBaseModel.owner_scope_type,
                    KnowledgeBaseModel.owner_scope_id,
                ).where(
                    KnowledgeBaseModel.id.in_(valid_ids),
                    KnowledgeBaseModel.is_active.is_(True),
                )
            )
            readable_ids: set[str] = set()
            manageable_ids: set[str] = set()
            for row in rows.all():
                kb_id = str(row.id)
                owner_scope = owner_scope_from_columns(
                    row.owner_provider,
                    row.owner_scope_type,
                    row.owner_scope_id,
                )
                if projection is None:
                    if owner_scope is None:
                        readable_ids.add(kb_id)
                        manageable_ids.add(kb_id)
                else:
                    if projection.allows(kb_id=kb_id, owner_scope=owner_scope, manage=False):
                        readable_ids.add(kb_id)
                    if projection.allows(kb_id=kb_id, owner_scope=owner_scope, manage=True):
                        manageable_ids.add(kb_id)
            return KnowledgeBaseAssignmentAuthorization(
                readable_ids=frozenset(readable_ids),
                manageable_ids=frozenset(manageable_ids),
            )

        if session is not None:
            return await project(session)
        db = await get_database()
        async with db.async_session_factory() as owned_session:
            return await project(owned_session)

    return authorize


async def runtime_visible_knowledge_base_scope(
    kb_ids: list[str],
    *,
    session: Any | None = None,
) -> list[str]:
    """Project IDs through execution authority while preserving input order."""
    authorizer = await runtime_knowledge_base_assignment_authorizer()
    if authorizer is None or not kb_ids:
        return kb_ids
    authorization = await authorizer(list(dict.fromkeys(kb_ids)), session)
    return [kb_id for kb_id in kb_ids if kb_id in authorization.readable_ids]


__all__ = [
    "runtime_knowledge_base_assignment_authorizer",
    "runtime_visible_knowledge_base_scope",
]
