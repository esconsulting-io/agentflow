from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends, Query, Request, Response

from agentflow_core.agent_catalog.access import visible_agent_associations
from agentflow_core.agents.new_agent_template import NEW_AGENT_DEFAULT_KNOWLEDGE_BASE_IDS
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.endpoints.knowledge_bases import logger, router
from agentflow_core.app.endpoints.knowledge_bases.api_errors import KnowledgeBaseNotFound
from agentflow_core.app.endpoints.knowledge_bases.authorization import (
    KnowledgeBaseIdPath,
    get_authorized_kb_from_database,
    knowledge_base_owner_scope_path,
)
from agentflow_core.app.endpoints.knowledge_bases.catalog_access import (
    KnowledgeBaseCatalogAccess,
    denied_managed_file_identifiers,
    knowledge_base_catalog_access,
)
from agentflow_core.app.endpoints.knowledge_bases.response_models import KnowledgeBaseDetail, KnowledgeBaseSummary
from agentflow_core.app.endpoints.principal_guards import is_tenant_admin_user_principal
from agentflow_core.app.endpoints.resource_models import ResourceAgentRef
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.database.base import AgentRef
from agentflow_core.database.connection import get_database
from agentflow_core.database.session import DbRow
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.access_policy import can_write_knowledge_base
from agentflow_core.knowledge.kb_catalog_reads import read_catalog_rows
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.processing_status import get_processing_status
from agentflow_core.listing_cursor import decode_timestamp_cursor, encode_timestamp_cursor, listing_context
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import (
    KnowledgeBaseScopeAuthority,
    owner_scope_from_columns,
)
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from agentflow_core.database.session import DbSession

_KB_ADMIN_DETAIL = "Tenant admin permission required for this knowledge base operation."


@router.get(
    "",
    summary="List knowledge bases",
    response_model=list[KnowledgeBaseSummary],
    responses=api_error_responses(400, 403),
)
async def list_knowledge_bases(
    request: Request,
    response: Response,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    include_unavailable: Annotated[bool, Query(description="Include unavailable knowledge bases")] = False,
    management_view: Annotated[
        bool,
        Query(
            description=(
                "Source-management view: also list published empty indexes, and unavailable knowledge bases the caller "
                "created (every unavailable knowledge base for tenant admins)."
            )
        ),
    ] = False,
    name: Annotated[str | None, Query(min_length=1, max_length=255, description="Exact knowledge base name")] = None,
    search: Annotated[
        str | None, Query(max_length=255, description="Substring of the name or description, case-insensitive")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0, le=0, description="Deprecated; use cursor-based pagination.")] = 0,
    cursor: Annotated[
        str | None,
        Query(min_length=1, max_length=2048, description="The X-Next-Cursor header of the previous page"),
    ] = None,
) -> list[KnowledgeBaseSummary]:
    """Newest first; when more rows follow, the ``X-Next-Cursor`` response header holds the next page's cursor."""
    page = await read_knowledge_base_page(
        request,
        current_user,
        include_unavailable=include_unavailable,
        management_view=management_view,
        name=name,
        search=search,
        limit=limit,
        cursor=cursor,
    )
    if page.next_cursor is not None:
        response.headers["X-Next-Cursor"] = page.next_cursor
    summaries = await knowledge_base_summaries(
        page.rows,
        owner_scope_path=page.access.owner_scope_path,
        current_user=current_user,
        is_tenant_admin=page.access.is_tenant_admin,
    )
    logger.info(f"Returning {len(summaries)} knowledge bases")
    return summaries


@dataclass(frozen=True, slots=True)
class KnowledgeBasePage:
    rows: list[DbRow]
    next_cursor: str | None
    access: KnowledgeBaseCatalogAccess


async def read_knowledge_base_page(
    request: Request,
    current_user: AuthenticatedPrincipal,
    *,
    include_unavailable: bool = False,
    management_view: bool = False,
    name: str | None = None,
    search: str | None = None,
    limit: int,
    cursor: str | None = None,
    session: DbSession | None = None,
) -> KnowledgeBasePage:
    """One page of the knowledge bases ``GET /knowledge-bases`` shows the caller, joining ``session`` when given."""
    access = await knowledge_base_catalog_access(request, current_user, include_unavailable=include_unavailable)
    context = listing_context(
        listing="knowledge_bases",
        tenant=current_user.tenant_name,
        caller=current_user.user_id,
        access_sql=access.sql,
        access_params=access.params,
        include_unavailable=include_unavailable,
        management_view=management_view,
        name=name,
        search=search,
    )
    db = await get_database()
    async with session_scope(db, session) as session:
        where_clause = (
            "WHERE (k.published_at IS NOT NULL OR k.source_index_empty) AND k.archived_at IS NULL"
            if management_view
            else "WHERE k.published_at IS NOT NULL AND k.archived_at IS NULL"
        )
        params: dict[str, object] = {**access.params, "limit": limit + 1}
        if not include_unavailable and not (management_view and access.is_tenant_admin):
            if management_view:
                where_clause += " AND (k.available = true OR k.created_by_user_id = :catalog_user_id)"
            else:
                where_clause += " AND k.available = true"
        where_clause += access.sql
        if name is not None:
            where_clause += " AND k.name = :name"
            params["name"] = name
        if search:
            # Escape `\`, `%`, and `_` so user input matches as a literal
            # substring; otherwise a search for `100%` would ILIKE-match
            # "100" followed by any string and `a_b` would match any
            # three-char span starting `a` ending `b`.
            escaped_search = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where_clause += " AND (k.name ILIKE :search OR k.description ILIKE :search)"
            params["search"] = f"%{escaped_search}%"
        if cursor is not None:
            try:
                after_created_at, after_id = decode_timestamp_cursor(cursor, context=context, field="created_at")
            except ValueError as exc:
                raise ApiError(
                    400, ErrorCode.INVALID_LISTING_CURSOR, "Use the exact X-Next-Cursor returned for this listing."
                ) from exc
            where_clause += " AND (k.created_at, k.id) < (:after_created_at, CAST(:after_id AS uuid))"
            params["after_created_at"] = after_created_at.replace(tzinfo=timezone.utc)
            params["after_id"] = after_id
        rows = await read_catalog_rows(session, where_clause=where_clause, params=params)
    if len(rows) <= limit:
        return KnowledgeBasePage(rows=list(rows), next_cursor=None, access=access)
    last = rows[limit - 1]
    next_cursor = encode_timestamp_cursor(last["created_at"], last["id"], context=context, field="created_at")
    return KnowledgeBasePage(rows=list(rows[:limit]), next_cursor=next_cursor, access=access)


async def knowledge_base_summaries(
    rows: Sequence[DbRow],
    *,
    owner_scope_path: tuple[ScopeRef, ...] | None,
    current_user: AuthenticatedPrincipal,
    is_tenant_admin: bool,
) -> list[KnowledgeBaseSummary]:
    """Catalog summaries for rows read by ``read_catalog_rows``, with the agents the caller can see."""
    scope_authority = KnowledgeBaseScopeAuthority(selected_path=owner_scope_path or ())
    agents_by_kb = visible_agent_associations(
        await AgentAssignmentStore(await get_database()).get_agent_refs_by_kb([row["id"] for row in rows]),
        principal=current_user,
    )
    return [
        KnowledgeBaseSummary.model_validate(
            _catalog_fields(
                row,
                scope_authority=scope_authority,
                can_write=can_write_knowledge_base(
                    created_by_user_id=row["created_by_user_id"],
                    user_id=current_user.user_id,
                    is_tenant_admin=is_tenant_admin,
                ),
                agents=agents_by_kb[row["id"]],
            )
        )
        for row in rows
    ]


def _owner_fields(
    owner_scope: ScopeRef | None,
    *,
    scope_authority: KnowledgeBaseScopeAuthority,
    can_write: bool,
) -> dict[str, object]:
    return {
        "owner_scope": owner_scope,
        "scope_relation": scope_authority.relation(owner_scope),
        "editable": scope_authority.can_manage_owner(owner_scope) and can_write,
    }


def _catalog_fields(
    row: DbRow,
    *,
    scope_authority: KnowledgeBaseScopeAuthority,
    can_write: bool,
    agents: list[AgentRef],
) -> dict[str, Any]:
    """Catalog fields for one row, without constructing a runtime KnowledgeBase."""
    config = row["config"]
    source_type = config.get("source_type")
    source_config = config.get("source_config") or {}
    website_cfg = source_config.get("website") or {}
    processing_status = get_processing_status(source_config)
    if source_type != "website" and row["has_source_inventory"]:
        # The persisted job state is global; catalog processing reflects only the caller's visible originals.
        processing_status = row["visible_processing_status"]
    owner_scope = owner_scope_from_columns(row["owner_provider"], row["owner_scope_type"], row["owner_scope_id"])
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "source": "system" if row["managed_by"] == "system_kb" else "custom",
        "available": bool(row["available"]),
        "default_for_new_agent": row["id"] in NEW_AGENT_DEFAULT_KNOWLEDGE_BASE_IDS,
        "agents": [ResourceAgentRef(id=agent.id, name=agent.name) for agent in agents],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "tags": config.get("tags") or [],
        "group": config.get("group"),
        "icon": config.get("icon"),
        "icon_variant": config.get("icon_variant"),
        "icon_color": config.get("icon_color"),
        "animation_type": config.get("animation_type"),
        "source_type": source_type,
        "source_paths": config.get("source_paths") if source_type == "website" else [],
        # Every knowledge base indexes into pgvector; the field reports that backend.
        "vector_db_type": "pgvector",
        "chunk_size": config.get("chunk_size"),
        "overlap_percentage": config.get("overlap_percentage"),
        "chunking_strategy": config.get("chunking_strategy"),
        "embedding_model": config["embedding_model"],
        "enrichment_schema": config.get("enrichment_schema"),
        "contextual_model": config.get("contextual_model"),
        "contextual_batch_size": config.get("contextual_batch_size"),
        "context_max_chars": config.get("context_max_chars"),
        "multi_vector_fields": config.get("multi_vector_fields"),
        "default_title_alpha": config.get("default_title_alpha"),
        "default_field_alphas": config.get("default_field_alphas"),
        "reranker_model": config.get("reranker_model"),
        "reranker_top_n": config.get("reranker_top_n"),
        "source_config": config.get("source_config"),
        "processing_status": processing_status,
        "processing_error": website_cfg.get("processing_error"),
        "requires_refresh": bool(website_cfg.get("needs_refresh")) if source_type == "website" else False,
        "refresh_required_settings": list(website_cfg.get("refresh_required_settings") or []),
        "requires_reindex": bool(source_config.get("needs_reindex")),
        "searchable_index_fingerprint": website_cfg.get("searchable_index_fingerprint"),
        "searchable_index_version": website_cfg.get("searchable_index_version"),
        "file_count": int(row["file_count"]),
        "document_count": int(row["document_count"]),
        "chunk_count": int(row["chunk_count"]),
        "index_state": "empty" if row["source_index_empty"] else "ready",
        "enrichment_completed_at": row["enrichment_completed_at"],
        "is_public": row["is_public"],
        "created_by_user_id": row["created_by_user_id"],
        **_owner_fields(owner_scope, scope_authority=scope_authority, can_write=can_write),
    }


def _files_without_readable_content(row: DbRow) -> list[str]:
    """Originals that produced no text: retained sources in state ``empty``, else the KB's chunkless paths."""
    if row["has_source_inventory"]:
        return list(row["empty_source_names"])
    return [Path(path).name for path in row["config"].get("chunkless_source_paths", [])]


async def knowledge_base_detail(
    knowledge_base_id: str, request: Request, current_user: AuthenticatedPrincipal
) -> KnowledgeBaseDetail:
    """One KB's detail model, under the same management read authorization as ``GET``."""
    kb = await get_authorized_kb_from_database(knowledge_base_id, current_user, request=request, management=True)
    return await authorized_knowledge_base_detail(kb, request, current_user)


async def authorized_knowledge_base_detail(
    kb: KnowledgeBase, request: Request, current_user: AuthenticatedPrincipal, *, session: DbSession | None = None
) -> KnowledgeBaseDetail:
    """Detail of a KB the caller is already authorized to read, including a provisional (not yet published) KB."""
    owner_scope_path = await knowledge_base_owner_scope_path(request, current_user)
    scope_authority = KnowledgeBaseScopeAuthority(selected_path=owner_scope_path or ())
    is_tenant_admin = await is_tenant_admin_user_principal(current_user, detail=_KB_ADMIN_DETAIL)
    db = await get_database()
    async with session_scope(db, session) as scoped:
        rows = await read_catalog_rows(
            scoped,
            where_clause="WHERE k.id = :kb_id",
            params={
                "kb_id": kb.id,
                "limit": 1,
                "denied_files": denied_managed_file_identifiers(current_user),
            },
            include_stats=True,
        )
    if not rows:
        raise KnowledgeBaseNotFound(kb.id)
    row = rows[0]
    agents_by_kb = visible_agent_associations(
        await AgentAssignmentStore(db).get_agent_refs_by_kb([kb.id]), principal=current_user
    )
    return KnowledgeBaseDetail.model_validate(
        {
            **_catalog_fields(
                row,
                scope_authority=scope_authority,
                can_write=can_write_knowledge_base(
                    created_by_user_id=kb.created_by_user_id,
                    user_id=current_user.user_id,
                    is_tenant_admin=is_tenant_admin,
                ),
                agents=agents_by_kb[kb.id],
            ),
            "processing_stats": {
                "total_characters": int(row["total_characters"]),
                "total_words": int(row["total_words"]),
                "avg_chunk_size": float(row["average_chunk_size"]),
                "pdf_images_skipped": row["pdf_images_skipped"],
            },
            "files_without_readable_content": _files_without_readable_content(row),
        }
    )


@router.get(
    "/{knowledge_base_id}",
    summary="Get a knowledge base",
    response_model=KnowledgeBaseDetail,
    responses=api_error_responses(403, 404),
)
async def get_knowledge_base(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> KnowledgeBaseDetail:
    return await knowledge_base_detail(str(knowledge_base_id), request, current_user)
