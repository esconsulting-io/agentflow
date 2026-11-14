"""Helper functions for knowledge base endpoints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any
import uuid

from fastapi import HTTPException, Path, Request, status
import sqlalchemy as sa

from app.endpoints.knowledge_bases.scope_context import (
    resolve_knowledge_base_scope_context,
    scope_context_allows_knowledge_base,
)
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
from framework.knowledge.scope_policy import (
    KnowledgeBaseScopeAuthority,
    owner_scope_from_columns,
    scope_refs_from_runtime_path,
)
from framework.logging.enhanced_logger import get_logger
from framework.plugins.contracts import PluginProviderUnavailableError, ScopePath, ScopeRef
from framework.plugins.principal_adapter import to_plugin_auth_principal
from framework.plugins.registry import PluginProviderNotFoundError
from framework.services.access_control_service import verify_conversation_access
from framework.services.conversation_service import ConversationService
from framework.services.knowledge_base_assignments import (
    KnowledgeBaseAssignmentAuthorization,
    KnowledgeBaseAssignmentAuthorizer,
)
from framework.services.scoped_config_effective_service import ScopedConfigEffectiveService

logger = get_logger()
_REQUEST_SCOPE_DECISION_REQUIRED = object()

KnowledgeBaseIdPath = Annotated[uuid.UUID, Path(description="The knowledge base id")]


async def _selected_knowledge_base_scope(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> tuple[str, ScopePath] | None:
    """Resolve an optional Admin-selected scope; never trust headers alone."""
    if getattr(current_user, "token_use", None) == RUNTIME_SESSION_TOKEN_USE:
        return None
    if selected_scope_from_headers(request) is None:
        return None
    resolved = await resolve_admin_scope_selection(
        request,
        current_user,
        scope_label="Knowledge base",
        admin_detail="Tenant admin permission required for scoped knowledge bases.",
    )
    if resolved is None:  # Defensive: the selected leaf above makes this unreachable.
        raise RuntimeError("Selected knowledge-base scope did not resolve")
    return resolved


async def selected_knowledge_base_scope_path(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> tuple[ScopeRef, ...] | None:
    """Return the verified browser selection or an internally verified scope.

    Runtime-session tokens carry a sealed effective resource document and are
    enforced by ``runtime_resource_is_enabled`` instead. Ordinary principals
    may carry a scope path after ``get_execution_principal`` has verified the
    browser headers; that path must not be mistaken for a sealed runtime token.
    """
    if getattr(current_user, "token_use", None) == RUNTIME_SESSION_TOKEN_USE:
        return None

    cache_key = "_agentflow_kb_selected_scope_path"
    if request is not None and hasattr(request.state, cache_key):
        return getattr(request.state, cache_key)

    selected_path: tuple[ScopeRef, ...] | None = None
    if request is not None and selected_scope_from_headers(request) is not None:
        resolved = await _selected_knowledge_base_scope(request, current_user)
        if resolved is not None:
            _provider_id, scope_path = resolved
            selected_path = tuple(segment.ref for segment in scope_path.segments)
    elif has_runtime_scope_context(current_user):
        provider = current_user.runtime_provider
        selected_path = scope_refs_from_runtime_path(current_user.runtime_scope_path)
        if (
            not isinstance(provider, str)
            or not provider
            or provider != provider.strip()
            or not selected_path
            or selected_path[0].provider != provider
        ):
            raise HTTPException(status_code=403, detail="Knowledge-base scope is invalid.")

    if request is not None:
        setattr(request.state, cache_key, selected_path)
    return selected_path


async def knowledge_base_owner_scope_path(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> tuple[ScopeRef, ...] | None:
    """Return the immutable-owner boundary for browser and runtime callers."""
    from app.endpoints.knowledge_bases.scope_context import _require_selected_scope

    if getattr(current_user, "token_use", None) != RUNTIME_SESSION_TOKEN_USE:
        selected_path = await selected_knowledge_base_scope_path(request, current_user)
    else:
        raw_path = getattr(current_user, "runtime_scope_path", ())
        selected_path = scope_refs_from_runtime_path(raw_path) if raw_path else None
        if raw_path and not selected_path:
            raise HTTPException(status_code=403, detail="Knowledge-base scope is invalid.")
    if selected_path is None:
        _require_selected_scope(creation=False)
    return selected_path


async def selected_knowledge_base_operation_scope(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> tuple[tuple[ScopeRef, ...] | None, AuthenticatedPrincipal]:
    """Verify the selected owner and resolve funding for paid KB operations."""
    if getattr(current_user, "token_use", None) == RUNTIME_SESSION_TOKEN_USE:
        selected_path = await knowledge_base_owner_scope_path(request, current_user)
        if selected_path is None:
            from app.endpoints.knowledge_bases.scope_context import _require_selected_scope

            _require_selected_scope(creation=True)
        return selected_path, current_user
    resolved = await _selected_knowledge_base_scope(request, current_user)
    if resolved is None:
        from app.endpoints.knowledge_bases.scope_context import _require_selected_scope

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
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Knowledge-base scope is invalid or no longer authorized.",
        ) from exc
    scoped_principal = principal_with_verified_scope(
        current_user,
        provider_id=provider_id,
        scope_path=scope_path,
    ).model_copy(update={"runtime_budget_context": budget_context})
    selected_path = tuple(segment.ref for segment in scope_path.segments)
    request.state._agentflow_kb_selected_scope_path = selected_path
    return selected_path, scoped_principal


async def prepare_knowledge_base_scope_access(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> tuple[ScopeRef, ...] | None:
    """Prime one request's verified path and effective bindings before fan-out."""
    selected_scope_path = await selected_knowledge_base_scope_path(request, current_user)
    if selected_scope_path is None:
        return None
    effective_cache_key = "_agentflow_kb_effective_scope_config"
    if getattr(request.state, effective_cache_key, None) is None:
        effective = await ScopedConfigEffectiveService().get_effective_config(
            provider=selected_scope_path[0].provider,
            path=selected_scope_path,
        )
        setattr(request.state, effective_cache_key, effective)
    return selected_scope_path


def knowledge_base_binding_target(scope_path: tuple[ScopeRef, ...] | None) -> dict[str, str] | None:
    if scope_path is None:
        return None
    leaf = scope_path[-1]
    return {"provider": leaf.provider, "scope_type": leaf.scope_type, "scope_id": leaf.scope_id}


async def selected_scope_allows_knowledge_base(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
    kb_id: str,
    *,
    owner_scope: ScopeRef | None,
    write: bool = False,
    selected_scope_path: tuple[ScopeRef, ...] | None = None,
) -> bool:
    """Apply the Admin-selected scope to direct-ID KB access.

    Ownership is the maximum visibility boundary. Bindings may disable a KB
    inside that boundary, but can never transfer ownership or turn inherited
    read access into lifecycle-management authority.
    """
    if selected_scope_path is None:
        selected_scope_path = await knowledge_base_owner_scope_path(request, current_user)
    if selected_scope_path is None:
        # An omitted scope selection is the legacy ownerless namespace, not a
        # request to bypass immutable ownership across every configured scope.
        return owner_scope is None

    authority = KnowledgeBaseScopeAuthority(selected_path=selected_scope_path)
    if write:
        return authority.can_manage_owner(owner_scope)
    if not authority.can_read_owner(owner_scope):
        return False
    if getattr(current_user, "token_use", None) == RUNTIME_SESSION_TOKEN_USE:
        # Runtime-session bindings are signed into the principal and checked by
        # runtime_resource_is_enabled at each caller. Do not replace that
        # sealed decision with a fresh control-plane lookup here.
        return True

    cache: dict[tuple[str, bool], bool] | None = None
    cache_key = "_agentflow_kb_scope_decisions"
    if request is not None:
        cache = getattr(request.state, cache_key, None)
        if cache is None:
            cache = {}
            setattr(request.state, cache_key, cache)
        cached = cache.get((kb_id, write))
        if cached is not None:
            return cached

    effective_cache_key = "_agentflow_kb_effective_scope_config"
    effective = getattr(request.state, effective_cache_key, None) if request is not None else None
    if effective is None:
        effective = await ScopedConfigEffectiveService().get_effective_config(
            provider=selected_scope_path[0].provider,
            path=selected_scope_path,
        )
        if request is not None:
            setattr(request.state, effective_cache_key, effective)
    allowed = any(
        binding.resource_type == "knowledge_base" and binding.resource_id == kb_id
        for binding in effective.effective_resource_bindings
    )
    if cache is not None:
        cache[(kb_id, write)] = allowed
    return allowed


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
    request: Request | None | object = _REQUEST_SCOPE_DECISION_REQUIRED,
    write: bool = False,
    require_available: bool = False,
    metadata_only: bool = False,
    management: bool = False,
) -> KnowledgeBase:
    """Enforce same-tenant owner/public/admin access; management reads never initialize an index."""
    if request is _REQUEST_SCOPE_DECISION_REQUIRED:
        raise TypeError("request= must be provided explicitly for knowledge-base authorization")
    if request is not None and not isinstance(request, Request):
        raise TypeError("request= must be a Request or None")
    selected_scope_path = await knowledge_base_owner_scope_path(request, current_user)
    is_admin = await _is_tenant_admin(current_user)
    # Search callers use the runtime (connection-only) load. Source-loading here made every
    # write-authorized request (PUT, update-files, reindex submit) synchronously
    # re-chunk and re-embed from the local staging directory whenever the KB's
    # cache fingerprint had changed — a latency and cost hazard that also
    # depends on staging files existing on the serving replica. Mutating
    # operations own their source loading explicitly (``add_content`` and
    # ``_rebuild_with_source_paths`` construct their own sources).
    if management:
        kb = await load_knowledge_base_without_initialization(kb_id, include_unavailable=True, include_empty=True)
        if kb is None:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    elif metadata_only:
        # Chat preflight authorizes persisted metadata; retrieval owns source resolution.
        kb = await load_knowledge_base_without_initialization(kb_id)
        if kb is None or (not kb.available and not (write or is_admin)):
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    else:
        kb = await get_kb_from_database(
            kb_id,
            include_unavailable=write or is_admin,
            load_source=False,
        )
    resolved_kb_id = str(getattr(kb, "id", None) or kb_id)
    if not await selected_scope_allows_knowledge_base(
        request,
        current_user,
        resolved_kb_id,
        owner_scope=getattr(kb, "owner_scope", None),
        write=write,
        selected_scope_path=selected_scope_path,
    ):
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    if not runtime_resource_is_enabled(
        current_user,
        resource_type="knowledge_base",
        resource_name=getattr(kb, "name", None) or kb_id,
        resource_id=str(getattr(kb, "id", None) or kb_id),
    ):
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    if require_available and not kb.available:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    if management and not kb.available and not (write or is_admin or kb.created_by_user_id == current_user.user_id):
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
    request: Request | None | object = _REQUEST_SCOPE_DECISION_REQUIRED,
) -> KnowledgeBase:
    """Authorize deletion without initializing or reloading the KB source."""
    if request is _REQUEST_SCOPE_DECISION_REQUIRED:
        raise TypeError("request= must be provided explicitly for knowledge-base authorization")
    if request is not None and not isinstance(request, Request):
        raise TypeError("request= must be a Request or None")
    selected_scope_path = await knowledge_base_owner_scope_path(request, current_user)
    kb = await load_knowledge_base_without_initialization(kb_id, include_empty=True)
    if not kb:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    resolved_kb_id = str(getattr(kb, "id", None) or kb_id)
    if not await selected_scope_allows_knowledge_base(
        request,
        current_user,
        resolved_kb_id,
        owner_scope=getattr(kb, "owner_scope", None),
        write=True,
        selected_scope_path=selected_scope_path,
    ):
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    if not runtime_resource_is_enabled(
        current_user,
        resource_type="knowledge_base",
        resource_name=getattr(kb, "name", None) or kb_id,
        resource_id=str(getattr(kb, "id", None) or kb_id),
    ):
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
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


async def get_kb_by_name_from_database(
    name: str,
    *,
    owner_scope: ScopeRef | None = None,
) -> KnowledgeBase | None:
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
        owner_scope=owner_scope,
    )


@dataclass(frozen=True, slots=True)
class _KnowledgeBaseOwnerProjection:
    id: str
    owner_scope: ScopeRef | None


async def _knowledge_base_scope_authorizer(
    request: Request | None,
    current_user: AuthenticatedPrincipal,
) -> KnowledgeBaseAssignmentAuthorizer:
    """Build a batched owner/binding guard from the direct-route authority."""
    if request is None:
        # Internal/SDK callers still need the canonical signed-principal or
        # legacy-ownerless decision. Absence of an HTTP selector is no bypass.
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "state": {}})
    scope_context = await resolve_knowledge_base_scope_context(request, current_user)

    async def authorize(
        kb_ids: list[str],
        session: Any | None = None,
    ) -> KnowledgeBaseAssignmentAuthorization:
        if not kb_ids:
            return KnowledgeBaseAssignmentAuthorization(frozenset(), frozenset())
        uuid_ids = [uuid.UUID(kb_id) for kb_id in kb_ids]

        async def project(active_session: Any) -> KnowledgeBaseAssignmentAuthorization:
            rows = await active_session.execute(
                sa.select(
                    KnowledgeBaseModel.id,
                    KnowledgeBaseModel.owner_provider,
                    KnowledgeBaseModel.owner_scope_type,
                    KnowledgeBaseModel.owner_scope_id,
                ).where(
                    KnowledgeBaseModel.id.in_(uuid_ids),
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
) -> KnowledgeBaseAssignmentAuthorizer:
    """Build a batched management guard for durable KB assignments."""
    return await _knowledge_base_scope_authorizer(request, current_user)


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
    authorizer = await _knowledge_base_scope_authorizer(request, current_user)
    authorization = await authorizer(list(dict.fromkeys(kb_ids)), session)
    return [kb_id for kb_id in kb_ids if kb_id in authorization.readable_ids]
