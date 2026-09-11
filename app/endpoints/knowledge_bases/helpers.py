"""Helper functions for knowledge base endpoints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, NotRequired, TypedDict
import uuid

from fastapi import HTTPException, Request
import sqlalchemy as sa

from app.endpoints.knowledge_bases.scope_context import (
    foreign_knowledge_base,
    knowledge_base_creation_scope_path as knowledge_base_creation_scope_path,
    resolve_knowledge_base_scope_context,
    scope_context_allows_knowledge_base,
    selected_knowledge_base_scope_path as selected_knowledge_base_scope_path,
)
from app.endpoints.principal_guards import is_tenant_admin_user_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.database.connection import get_database
from framework.database.migration_models import KnowledgeBaseModel
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.knowledge.access_policy import (
    can_read_knowledge_base as _can_read_knowledge_base,
    read_policy_sql_predicate,
)
from framework.knowledge.kb_lookup import (
    load_knowledge_base,
    load_knowledge_base_by_name,
    load_knowledge_base_for_runtime,
    load_knowledge_base_without_initialization,
)
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.scope_policy import owner_scope_from_columns
from framework.logging.enhanced_logger import get_logger
from framework.plugins.contracts import ScopeRef
from framework.services.access_control_service import verify_conversation_access
from framework.services.conversation_service import ConversationService
from framework.services.knowledge_base_assignments import (
    KnowledgeBaseAssignmentAuthorization,
    KnowledgeBaseAssignmentAuthorizer,
)

logger = get_logger()


@dataclass(frozen=True, slots=True)
class _KnowledgeBaseOwnerProjection:
    id: str
    owner_scope: ScopeRef | None


class RequestScopeKwargs(TypedDict):
    request: NotRequired[Request]


def request_scope_kwargs(request: Request | None) -> RequestScopeKwargs:
    """Forward real HTTP context without breaking direct-call test doubles."""
    return {"request": request} if request is not None else {}


async def _knowledge_base_scope_authorizer(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> KnowledgeBaseAssignmentAuthorizer | None:
    """Build a batched owner/binding guard from the direct-route authority."""
    if request is None:
        return None
    scope_context = await resolve_knowledge_base_scope_context(request, current_user)

    async def authorize(
        kb_ids: list[str],
        session: Any | None = None,
    ) -> KnowledgeBaseAssignmentAuthorization:
        if not kb_ids:
            return KnowledgeBaseAssignmentAuthorization(frozenset(), frozenset())
        if scope_context.authority is None:
            unscoped_ids = frozenset(kb_ids)
            return KnowledgeBaseAssignmentAuthorization(unscoped_ids, unscoped_ids)

        async def project(active_session: Any) -> KnowledgeBaseAssignmentAuthorization:
            rows = await active_session.execute(
                sa.select(
                    KnowledgeBaseModel.id,
                    KnowledgeBaseModel.owner_provider,
                    KnowledgeBaseModel.owner_scope_type,
                    KnowledgeBaseModel.owner_scope_id,
                ).where(
                    KnowledgeBaseModel.id.in_([uuid.UUID(kb_id) for kb_id in kb_ids]),
                    KnowledgeBaseModel.is_active.is_(True),
                )
            )
            knowledge_bases = rows.all()
            readable_ids: set[str] = set()
            manageable_ids: set[str] = set()
            for kb in knowledge_bases:
                projection = _KnowledgeBaseOwnerProjection(
                    id=str(kb.id),
                    owner_scope=owner_scope_from_columns(
                        kb.owner_provider,
                        kb.owner_scope_type,
                        kb.owner_scope_id,
                    ),
                )
                if await scope_context_allows_knowledge_base(scope_context, projection, manage=False):
                    readable_ids.add(projection.id)
                if await scope_context_allows_knowledge_base(scope_context, projection, manage=True):
                    manageable_ids.add(projection.id)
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


async def knowledge_base_assignment_authorizer(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> KnowledgeBaseAssignmentAuthorizer | None:
    """Build a batched management guard for durable KB assignments."""
    return await _knowledge_base_scope_authorizer(request, current_user)


async def visible_knowledge_base_ids(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
    kb_ids: list[str],
) -> list[str]:
    """Project assigned IDs through selected/runtime read authority in one query."""
    authorizer = await _knowledge_base_scope_authorizer(request, current_user)
    if authorizer is None or not kb_ids:
        return kb_ids
    authorization = await authorizer(list(dict.fromkeys(kb_ids)), None)
    return [kb_id for kb_id in kb_ids if kb_id in authorization.readable_ids]


def knowledge_base_binding_target(scope_path: tuple[ScopeRef, ...] | None) -> dict[str, str] | None:
    if scope_path is None:
        return None
    leaf = scope_path[-1]
    return {"provider": leaf.provider, "scope_type": leaf.scope_type, "scope_id": leaf.scope_id}


async def _is_tenant_admin(current_user: AuthenticatedPrincipal) -> bool:
    return await is_tenant_admin_user_principal(
        current_user,
        detail="Tenant admin permission required for this knowledge base operation.",
    )


async def can_read_knowledge_base(kb: KnowledgeBase, current_user: AuthenticatedPrincipal) -> bool:
    """Return whether the principal may read this KB within the current tenant DB."""
    return _can_read_knowledge_base(
        kb,
        user_id=current_user.user_id,
        is_tenant_admin=await _is_tenant_admin(current_user),
    )


async def can_write_knowledge_base(kb: KnowledgeBase, current_user: AuthenticatedPrincipal) -> bool:
    """Return whether the principal may mutate this KB within the current tenant DB."""
    if kb.created_by_user_id is not None and kb.created_by_user_id == current_user.user_id:
        return True
    return await _is_tenant_admin(current_user)


async def get_authorized_kb_from_database(
    kb_id: str,
    current_user: AuthenticatedPrincipal,
    *,
    request: Request | None = None,
    write: bool = False,
    require_available: bool = False,
) -> KnowledgeBase:
    """Load a KB and enforce same-tenant owner/public/admin access."""
    is_admin = await _is_tenant_admin(current_user)
    scope_context = await resolve_knowledge_base_scope_context(request, current_user) if request is not None else None
    # Always the runtime (connection-only) load. Source-loading here made every
    # write-authorized request (PUT, update-files, reindex submit) synchronously
    # re-chunk and re-embed from the local staging directory whenever the KB's
    # cache fingerprint had changed — a latency and cost hazard that also
    # depends on staging files existing on the serving replica. Mutating
    # operations own their source loading explicitly (``add_content`` and
    # ``_rebuild_with_source_paths`` construct their own sources).
    kb = await get_kb_from_database(
        kb_id,
        include_unavailable=write or is_admin,
        load_source=False,
    )
    if not runtime_resource_is_enabled(
        current_user,
        resource_type="knowledge_base",
        resource_name=getattr(kb, "name", None) or kb_id,
        resource_id=str(getattr(kb, "id", None) or kb_id),
    ):
        raise foreign_knowledge_base(kb_id)
    if scope_context is not None and not await scope_context_allows_knowledge_base(scope_context, kb, manage=write):
        raise foreign_knowledge_base(kb_id)
    if require_available and not kb.available:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    if write:
        allowed = (kb.created_by_user_id is not None and kb.created_by_user_id == current_user.user_id) or is_admin
    else:
        allowed = _can_read_knowledge_base(
            kb,
            user_id=current_user.user_id,
            is_tenant_admin=is_admin,
        )
    if not allowed:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    return kb


async def get_authorized_kb_for_deletion(
    kb_id: str,
    current_user: AuthenticatedPrincipal,
    *,
    request: Request | None = None,
) -> KnowledgeBase:
    """Authorize deletion without initializing or reloading the KB source."""
    scope_context = await resolve_knowledge_base_scope_context(request, current_user) if request is not None else None
    kb = await load_knowledge_base_without_initialization(kb_id)
    if not kb:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    if not runtime_resource_is_enabled(
        current_user,
        resource_type="knowledge_base",
        resource_name=getattr(kb, "name", None) or kb_id,
        resource_id=str(getattr(kb, "id", None) or kb_id),
    ):
        raise foreign_knowledge_base(kb_id)
    if scope_context is not None and not await scope_context_allows_knowledge_base(scope_context, kb, manage=True):
        raise foreign_knowledge_base(kb_id)
    if not await can_write_knowledge_base(kb, current_user):
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    return kb


async def knowledge_base_access_predicate(
    current_user: AuthenticatedPrincipal, *, table_alias: str = "k"
) -> tuple[str, dict[str, str]]:
    """SQL predicate fragment for catalog/list queries using the same read policy."""
    return read_policy_sql_predicate(
        table_alias=table_alias,
        user_id=current_user.user_id,
        is_tenant_admin=await _is_tenant_admin(current_user),
    )


async def resolve_history_for_rewrite(
    *,
    conversation_id: str | None,
    enable_query_rewrite: bool,
    user_id: str,
) -> list[dict[str, Any]] | None:
    """Fetch recent turns for conversation-aware KB query rewriting.

    Returns None when the caller didn't opt in (`enable_query_rewrite=False`
    or no `conversation_id`). When opted in, a missing/inaccessible
    conversation degrades silently to "no history" — the KB search itself
    shouldn't 404 because an optional enrichment can't find its context.
    """
    if not enable_query_rewrite or not conversation_id:
        return None
    if not await verify_conversation_access(conversation_id, user_id):
        logger.warning(
            f"Query rewrite requested against inaccessible conversation_id={conversation_id!r}; skipping rewrite"
        )
        return None
    return await ConversationService.recent_history_for_rewrite(conversation_id)


async def ensure_kb_connected(kb: KnowledgeBase) -> None:
    """Open the vector DB connection without re-running source loading.

    Read paths (list / detail) only need metadata + chunk counts, never
    ``source.load()``. ``initialize(load_source=False)`` skips the work that
    would re-trigger enrichment for a fully-built KB.
    """
    if not kb._initialized:
        try:
            await kb.initialize(load_source=False)
        except (RuntimeError, OSError) as e:
            logger.warning(f"Could not connect KB '{kb.name}': {e}")


async def get_kb_from_database(
    kb_id: str,
    *,
    include_unavailable: bool = False,
    load_source: bool = True,
) -> KnowledgeBase:
    """Load a knowledge base by id or name. Raises 404 if missing."""
    loader = load_knowledge_base if load_source else load_knowledge_base_for_runtime
    kb = await loader(
        kb_id,
        include_unavailable=include_unavailable,
    )
    if not kb:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    return kb


async def get_kb_by_name_from_database(name: str) -> KnowledgeBase | None:
    """
    Load a knowledge base by name from the database.

    Args:
        name: Knowledge base name

    Returns:
        KnowledgeBase instance or None if not found
    """
    return await load_knowledge_base_by_name(
        name,
        include_unavailable=True,
    )
