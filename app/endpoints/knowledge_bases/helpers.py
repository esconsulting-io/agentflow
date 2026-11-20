"""Knowledge-base endpoint authorization and request helpers.

Every KB route resolves the caller's owner scope here once per request:

- ``knowledge_base_owner_scope_path``: the verified owner boundary (selected scope or signed runtime scope).
- ``resolve_knowledge_base_scope``: that boundary plus the scope's KB bindings, as one ``KnowledgeBaseScopeProjection``.
- ``get_authorized_kb_from_database``: one KB by id, under the owner, binding, runtime-decision and read/write rules.
- ``knowledge_base_assignment_authorizer`` / ``visible_knowledge_base_ids``: the same scope rules for a batch of ids,
  in one query.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any
import uuid

from fastapi import HTTPException, Path, Request, status
import sqlalchemy as sa

from app.endpoints.knowledge_bases.api_errors import KnowledgeBaseAccessDenied, KnowledgeBaseNotFound
from app.endpoints.principal_guards import is_tenant_admin_user_principal
from app.endpoints.scope_selection import principal_with_verified_scope, resolve_admin_scope_selection
from app.middleware.auth0_middleware import (
    RUNTIME_SESSION_TOKEN_USE,
    AuthenticatedPrincipal,
    selected_scope_from_headers,
)
from framework.budget.contributed_context import resolve_budget_context
from framework.database.connection import get_database
from framework.database.migration_models import KnowledgeBaseModel
from framework.execution.scoped_runtime import has_runtime_scope_context, runtime_resource_is_enabled
from framework.knowledge.access_policy import can_read_knowledge_base, can_write_knowledge_base
from framework.knowledge.kb_lookup import load_knowledge_base_for_runtime, load_knowledge_base_without_initialization
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.scope_policy import (
    KNOWLEDGE_BASE_SCOPE_ENFORCEMENT_ENV,
    KnowledgeBaseScopeAuthority,
    KnowledgeBaseScopeEnforcementError,
    KnowledgeBaseScopeProjection,
    scope_refs_from_runtime_path,
    strict_knowledge_base_creation_enabled,
    strict_knowledge_base_reads_enabled,
)
from framework.plugins.contracts import PluginProviderUnavailableError, ScopePath, ScopeRef
from framework.plugins.principal_adapter import to_plugin_auth_principal
from framework.plugins.registry import PluginProviderNotFoundError
from framework.services.access_control_service import verify_conversation_access
from framework.services.conversation_service import ConversationService
from framework.services.knowledge_base_assignments import KnowledgeBaseAssignmentAuthorizer
from framework.services.knowledge_base_scope_service import (
    knowledge_base_scope_allows,
    knowledge_base_scope_authorizer,
    runtime_session_knowledge_base_projection,
)
from framework.services.scoped_config_effective_service import ScopedConfigEffectiveService

KnowledgeBaseIdPath = Annotated[uuid.UUID, Path(description="The knowledge base id")]

_OWNER_PATH_STATE_KEY = "_agentflow_kb_owner_scope_path"
_SCOPE_STATE_KEY = "_agentflow_kb_scope"
_SCOPE_LOCK_STATE_KEY = "_agentflow_kb_scope_lock"
_INVALID_SCOPE_DETAIL = "Knowledge-base scope is invalid."


def _require_selected_scope(*, creation: bool) -> None:
    """Refuse an unscoped request when the enforcement mode requires a selected scope."""
    try:
        required = strict_knowledge_base_creation_enabled() if creation else strict_knowledge_base_reads_enabled()
    except KnowledgeBaseScopeEnforcementError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"{KNOWLEDGE_BASE_SCOPE_ENFORCEMENT_ENV} is invalid; knowledge-base access is unavailable.",
        ) from exc
    if required:
        raise KnowledgeBaseAccessDenied("Knowledge-base scope selection is required.")


async def _verified_header_scope(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> tuple[str, ScopePath] | None:
    """Verify the Admin-selected scope headers; ``None`` when the request selects no scope."""
    if selected_scope_from_headers(request) is None:
        return None
    return await resolve_admin_scope_selection(
        request,
        current_user,
        scope_label="Knowledge base",
        admin_detail="Tenant admin permission required for scoped knowledge bases.",
    )


async def _verified_owner_scope_path(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> tuple[ScopeRef, ...] | None:
    if current_user.token_use == RUNTIME_SESSION_TOKEN_USE:
        if not current_user.runtime_scope_path:
            return None
        path = scope_refs_from_runtime_path(current_user.runtime_scope_path)
        if not path:
            raise KnowledgeBaseAccessDenied(_INVALID_SCOPE_DETAIL)
        return path
    resolved = await _verified_header_scope(request, current_user) if request is not None else None
    if resolved is not None:
        _provider_id, scope_path = resolved
        return tuple(segment.ref for segment in scope_path.segments)
    if not has_runtime_scope_context(current_user):
        return None
    provider = current_user.runtime_provider
    path = scope_refs_from_runtime_path(current_user.runtime_scope_path)
    if not provider or provider != provider.strip() or not path or path[0].provider != provider:
        raise KnowledgeBaseAccessDenied(_INVALID_SCOPE_DETAIL)
    return path


async def knowledge_base_owner_scope_path(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> tuple[ScopeRef, ...] | None:
    """Return the caller's verified owner boundary, cached on the request.

    Runtime-session tokens carry a sealed scope path. Other principals use the Admin-selected scope headers, verified
    against the caller's scope authority, or a scope path that ``get_execution_principal`` already verified. ``None``
    is the ownerless namespace, refused when the enforcement mode requires a selected scope.
    """
    if request is not None and hasattr(request.state, _OWNER_PATH_STATE_KEY):
        return getattr(request.state, _OWNER_PATH_STATE_KEY)
    path = await _verified_owner_scope_path(request, current_user)
    if path is None:
        _require_selected_scope(creation=False)
    if request is not None:
        setattr(request.state, _OWNER_PATH_STATE_KEY, path)
    return path


async def selected_knowledge_base_operation_scope(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> tuple[tuple[ScopeRef, ...] | None, AuthenticatedPrincipal]:
    """Verify the selected owner and resolve funding for paid KB operations."""
    if current_user.token_use == RUNTIME_SESSION_TOKEN_USE:
        selected_path = await knowledge_base_owner_scope_path(request, current_user)
        if selected_path is None:
            _require_selected_scope(creation=True)
        return selected_path, current_user
    resolved = await _verified_header_scope(request, current_user)
    if resolved is None:
        _require_selected_scope(creation=True)
        return None, current_user
    provider_id, scope_path = resolved
    try:
        budget_context = await resolve_budget_context(
            principal=to_plugin_auth_principal(current_user),
            tenant_name=current_user.tenant_name,
            scope_path=scope_path,
        )
    except (PluginProviderNotFoundError, PluginProviderUnavailableError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Knowledge-base scope resolution is temporarily unavailable.",
        ) from exc
    except (TypeError, ValueError) as exc:
        raise KnowledgeBaseAccessDenied("Knowledge-base scope is invalid or no longer authorized.") from exc
    scoped_principal = principal_with_verified_scope(
        current_user,
        provider_id=provider_id,
        scope_path=scope_path,
    ).model_copy(update={"runtime_budget_context": budget_context})
    selected_path = tuple(segment.ref for segment in scope_path.segments)
    setattr(request.state, _OWNER_PATH_STATE_KEY, selected_path)
    return selected_path, scoped_principal


async def _resolve_knowledge_base_scope(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> KnowledgeBaseScopeProjection | None:
    path = await knowledge_base_owner_scope_path(request, current_user)
    if current_user.token_use == RUNTIME_SESSION_TOKEN_USE:
        return runtime_session_knowledge_base_projection(current_user)
    if path is None:
        return None
    effective = await ScopedConfigEffectiveService().get_effective_config(provider=path[0].provider, path=path)
    return KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(selected_path=path),
        effective_kb_ids=frozenset(
            binding.resource_id
            for binding in effective.effective_resource_bindings
            if binding.resource_type == "knowledge_base"
        ),
        exact_projection=True,
    )


async def resolve_knowledge_base_scope(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> KnowledgeBaseScopeProjection | None:
    """Return the caller's KB read/manage ceiling, resolved once per request.

    A selected scope reads its own and ancestor-owned KBs that its effective bindings enable; a runtime-session token
    reads within its signed path and governed catalog. ``None`` means no scope is selected: only ownerless KBs are in
    reach. Concurrent callers on one request share a single resolution.
    """
    if request is None:
        return await _resolve_knowledge_base_scope(None, current_user)
    if hasattr(request.state, _SCOPE_STATE_KEY):
        return getattr(request.state, _SCOPE_STATE_KEY)
    lock = getattr(request.state, _SCOPE_LOCK_STATE_KEY, None)
    if lock is None:
        lock = asyncio.Lock()
        setattr(request.state, _SCOPE_LOCK_STATE_KEY, lock)
    async with lock:
        if not hasattr(request.state, _SCOPE_STATE_KEY):
            setattr(request.state, _SCOPE_STATE_KEY, await _resolve_knowledge_base_scope(request, current_user))
        return getattr(request.state, _SCOPE_STATE_KEY)


async def prepare_knowledge_base_scope_access(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> None:
    """Resolve the request's KB scope before concurrent per-KB authorization shares it."""
    await resolve_knowledge_base_scope(request, current_user)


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


async def get_authorized_kb_from_database(
    kb_id: str,
    current_user: AuthenticatedPrincipal,
    *,
    request: Request | None,
    write: bool = False,
    management: bool = False,
) -> KnowledgeBase:
    """Load one KB the caller may read, or with ``write`` change; every refusal is the same 404.

    ``management`` loads persisted metadata without opening the index, includes published empty indexes, and shows
    an unavailable KB to its creator. Otherwise the KB is loaded with its search runtime connected, and an unavailable
    KB only for writers and tenant admins. ``request`` carries the selected scope; ``None`` means the caller's
    signed or ownerless scope.
    """
    owner_path = await knowledge_base_owner_scope_path(request, current_user)
    is_admin = await _is_tenant_admin(current_user)
    if management:
        kb = await load_knowledge_base_without_initialization(kb_id, include_unavailable=True, include_empty=True)
    else:
        kb = await load_knowledge_base_for_runtime(kb_id, include_unavailable=write or is_admin)
    if kb is None:
        raise KnowledgeBaseNotFound(kb_id)
    if management and not (kb.available or write or is_admin or kb.created_by_user_id == current_user.user_id):
        raise KnowledgeBaseNotFound(kb_id)
    if owner_path is None:
        in_scope = kb.owner_scope is None
    elif write:
        in_scope = KnowledgeBaseScopeAuthority(selected_path=owner_path).can_manage_owner(kb.owner_scope)
    else:
        in_scope = knowledge_base_scope_allows(
            await resolve_knowledge_base_scope(request, current_user),
            kb_id=kb.id,
            owner_scope=kb.owner_scope,
            manage=False,
        )
    if not in_scope or not runtime_resource_is_enabled(
        current_user, resource_type="knowledge_base", resource_name=kb.name, resource_id=kb.id
    ):
        raise KnowledgeBaseNotFound(kb_id)
    if write:
        allowed = can_write_knowledge_base(
            created_by_user_id=kb.created_by_user_id, user_id=current_user.user_id, is_tenant_admin=is_admin
        )
    else:
        allowed = can_read_knowledge_base(kb, user_id=current_user.user_id, is_tenant_admin=is_admin)
    if not allowed:
        raise KnowledgeBaseNotFound(kb_id)
    return kb


async def knowledge_base_assignment_authorizer(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> KnowledgeBaseAssignmentAuthorizer:
    """Batch read and manage reach for KB ids under the caller's resolved scope."""
    return knowledge_base_scope_authorizer(await resolve_knowledge_base_scope(request, current_user))


async def visible_knowledge_base_ids(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
    kb_ids: list[str],
    *,
    session: Any | None = None,
) -> list[str]:
    """Project assigned IDs through selected/runtime read authority in one query."""
    if not kb_ids:
        return []
    authorize = await knowledge_base_assignment_authorizer(request, current_user)
    authorization = await authorize(list(dict.fromkeys(kb_ids)), session)
    return [kb_id for kb_id in kb_ids if kb_id in authorization.readable_ids]


async def resolve_history_for_rewrite(
    *,
    conversation_id: str | None,
    enable_query_rewrite: bool,
    user_id: str,
) -> list[dict[str, Any]] | None:
    """Fetch recent turns for conversation-aware KB query rewriting.

    Returns None when the caller didn't opt in (`enable_query_rewrite=False` or no `conversation_id`). A conversation
    the caller cannot read is a 404.
    """
    if not enable_query_rewrite or not conversation_id:
        return None
    if not await verify_conversation_access(conversation_id, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Conversation '{conversation_id}' not found")
    return await ConversationService.recent_history_for_rewrite(conversation_id)


async def ensure_kb_connected(kb: KnowledgeBase) -> None:
    """Open the vector DB connection without re-running source loading.

    Read paths (list / detail) only need metadata + chunk counts, never
    ``source.load()``. ``initialize(load_source=False)`` skips the work that
    would re-trigger enrichment for a fully-built KB.
    """
    if not kb._initialized:
        await kb.initialize(load_source=False)


async def knowledge_base_name_exists(name: str, *, owner_scope: ScopeRef | None) -> bool:
    """Return whether an active KB already uses ``name`` within ``owner_scope`` (``None``: the ownerless namespace)."""
    if owner_scope is None:
        owner_match = sa.and_(
            KnowledgeBaseModel.owner_provider.is_(None),
            KnowledgeBaseModel.owner_scope_type.is_(None),
            KnowledgeBaseModel.owner_scope_id.is_(None),
        )
    else:
        owner_match = sa.and_(
            KnowledgeBaseModel.owner_provider == owner_scope.provider,
            KnowledgeBaseModel.owner_scope_type == owner_scope.scope_type,
            KnowledgeBaseModel.owner_scope_id == owner_scope.scope_id,
        )
    db = await get_database()
    async with db.async_session_factory() as session:
        exists = await session.scalar(
            sa.select(
                sa.exists().where(
                    KnowledgeBaseModel.name == name,
                    KnowledgeBaseModel.is_active.is_(True),
                    owner_match,
                )
            )
        )
    return bool(exists)
