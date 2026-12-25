"""KB owner/binding scope ceilings applied to batches of KB ids, for HTTP and execution callers."""

from __future__ import annotations

from typing import Any
import uuid

import sqlalchemy as sa

from agentflow_core.context.tool_context import get_auth_principal, get_knowledge_base_scope
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import KnowledgeBaseModel
from agentflow_core.execution.scoped_runtime import (
    has_runtime_scope_context,
    runtime_effective_resources,
    runtime_resource_type_is_governed,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.knowledge_base_assignments import (
    KnowledgeBaseAssignmentAuthorization,
    KnowledgeBaseAssignmentAuthorizer,
)
from agentflow_core.plugins.catalog_scope import scope_refs_from_runtime_path
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import (
    KnowledgeBaseScopeAuthority,
    KnowledgeBaseScopeProjection,
    owner_scope_from_columns,
)


def runtime_session_knowledge_base_projection(principal: AuthenticatedPrincipal) -> KnowledgeBaseScopeProjection:
    """The KB ceiling signed into a runtime principal: its scope path, narrowed to its governed KB catalog.

    A tenant-level principal (no signed path) has no selected scope and reads tenant-wide KBs; a principal whose signed
    path is present but invalid reads none.
    """
    path = scope_refs_from_runtime_path(principal.runtime_scope_path)
    invalid_path = bool(principal.runtime_scope_path) and not path
    governed = runtime_resource_type_is_governed(principal, resource_type="knowledge_base")
    return KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(selected_path=path, deny_all=invalid_path),
        effective_kb_ids=(
            frozenset(runtime_effective_resources(principal).knowledge_bases or ()) if governed else None
        ),
        exact_projection=governed,
        runtime=True,
    )


def knowledge_base_scope_allows(
    projection: KnowledgeBaseScopeProjection | None,
    *,
    kb_id: str,
    owner_scope: ScopeRef | None,
    manage: bool,
) -> bool:
    """Apply a scope ceiling to one KB. Without a ceiling the caller has no selected scope."""
    if projection is None:
        authority = KnowledgeBaseScopeAuthority()
        return authority.can_manage_owner(owner_scope) if manage else authority.can_read_owner(owner_scope)
    return projection.allows(kb_id=kb_id, owner_scope=owner_scope, manage=manage)


def knowledge_base_scope_authorizer(
    projection: KnowledgeBaseScopeProjection | None,
) -> KnowledgeBaseAssignmentAuthorizer:
    """Decide read and manage reach for a batch of active KB ids under one ceiling, in one query."""

    async def authorize(
        kb_ids: list[str],
        session: Any | None = None,
    ) -> KnowledgeBaseAssignmentAuthorization:
        if not kb_ids:
            return KnowledgeBaseAssignmentAuthorization(frozenset(), frozenset())
        uuid_ids = [uuid.UUID(kb_id) for kb_id in dict.fromkeys(kb_ids)]

        async def project(active_session: Any) -> KnowledgeBaseAssignmentAuthorization:
            rows = await active_session.execute(
                sa.select(
                    KnowledgeBaseModel.id,
                    KnowledgeBaseModel.owner_provider,
                    KnowledgeBaseModel.owner_scope_type,
                    KnowledgeBaseModel.owner_scope_id,
                ).where(
                    KnowledgeBaseModel.id.in_(uuid_ids),
                    KnowledgeBaseModel.live(),
                )
            )
            readable_ids: set[str] = set()
            manageable_ids: set[str] = set()
            for row in rows.all():
                kb_id = str(row.id)
                owner_scope = owner_scope_from_columns(row.owner_provider, row.owner_scope_type, row.owner_scope_id)
                if knowledge_base_scope_allows(projection, kb_id=kb_id, owner_scope=owner_scope, manage=False):
                    readable_ids.add(kb_id)
                if knowledge_base_scope_allows(projection, kb_id=kb_id, owner_scope=owner_scope, manage=True):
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


async def runtime_knowledge_base_assignment_authorizer() -> KnowledgeBaseAssignmentAuthorizer:
    """Batch KB reach for the current execution: its bound projection, else the signed principal's ceiling."""
    projection = get_knowledge_base_scope()
    if projection is None:
        principal = get_auth_principal()
        if principal is not None and (
            has_runtime_scope_context(principal)
            or runtime_resource_type_is_governed(principal, resource_type="knowledge_base")
        ):
            projection = runtime_session_knowledge_base_projection(principal)
    return knowledge_base_scope_authorizer(projection)


async def runtime_visible_knowledge_base_scope(
    kb_ids: list[str],
    *,
    session: Any | None = None,
) -> list[str]:
    """Project IDs through execution authority while preserving input order."""
    if not kb_ids:
        return []
    authorizer = await runtime_knowledge_base_assignment_authorizer()
    authorization = await authorizer(list(dict.fromkeys(kb_ids)), session)
    return [kb_id for kb_id in kb_ids if kb_id in authorization.readable_ids]


__all__ = [
    "knowledge_base_scope_allows",
    "knowledge_base_scope_authorizer",
    "runtime_knowledge_base_assignment_authorizer",
    "runtime_session_knowledge_base_projection",
    "runtime_visible_knowledge_base_scope",
]
