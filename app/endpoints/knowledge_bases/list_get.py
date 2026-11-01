from typing import Annotated, Any

from fastapi import Depends, HTTPException, Path, Query, Request  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.catalog_access import knowledge_base_catalog_access
from app.endpoints.knowledge_bases.catalog_read import read_catalog_rows
from app.endpoints.knowledge_bases.helpers import (
    can_write_knowledge_base,
    get_authorized_kb_from_database,
    knowledge_base_owner_scope_path,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.connection import get_database
from framework.execution.scoped_runtime import runtime_resource_decisions
from framework.knowledge.processing_status import get_processing_status
from framework.knowledge.scope_policy import (
    KnowledgeBaseScopeAuthority,
    owner_scope_from_columns,
)
from framework.services.catalog_agent_associations import visible_agent_associations


@router.get("")
async def list_knowledge_bases(
    request: Request,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    include_unavailable: Annotated[bool, Query(description="Include globally unavailable knowledge bases")] = False,
    management: Annotated[bool, Query(description="Include published empty indexes for source management")] = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    search: Annotated[str | None, Query(max_length=255)] = None,
) -> list[dict[str, Any]]:
    access = await knowledge_base_catalog_access(request, current_user, include_unavailable=include_unavailable)
    owner_scope_path = access.owner_scope_path
    is_tenant_admin = access.is_tenant_admin
    db = await get_database()
    async with db.async_session_factory() as session:
        where_clause = (
            "WHERE (k.is_active = true OR k.source_index_empty = true)" if management else "WHERE k.is_active = true"
        )
        params: dict[str, object] = {**access.params, "limit": limit, "offset": offset}
        if not include_unavailable and not (management and is_tenant_admin):
            if management:
                where_clause += " AND (k.available = true OR k.created_by_user_id = :catalog_user_id)"
            else:
                where_clause += " AND k.available = true"
        where_clause += access.sql
        if search:
            # Escape `\`, `%`, and `_` so user input matches as a literal
            # substring; otherwise a search for `100%` would ILIKE-match
            # "100" followed by any string and `a_b` would match any
            # three-char span starting `a` ending `b`.
            escaped_search = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where_clause += " AND (k.name ILIKE :search OR k.description ILIKE :search)"
            params["search"] = f"%{escaped_search}%"
        rows = await read_catalog_rows(session, where_clause=where_clause, params=params)

    scope_authority = (
        KnowledgeBaseScopeAuthority(selected_path=owner_scope_path) if owner_scope_path is not None else None
    )
    kb_info_list = [
        _serialize_catalog_row(
            row,
            scope_authority=scope_authority,
            can_write=(row["created_by_user_id"] == current_user.user_id or is_tenant_admin),
        )
        for row in rows
    ]

    kb_id_list = [info["id"] for info in kb_info_list]
    agents_map = visible_agent_associations(await db.get_agent_names_by_kb(kb_id_list), principal=current_user)
    for info in kb_info_list:
        info["agents"] = agents_map[info["id"]]

    logger.info(f"Returning {len(kb_info_list)} knowledge bases")
    return kb_info_list


def _owner_projection(
    owner_scope: Any,
    *,
    scope_authority: KnowledgeBaseScopeAuthority | None,
    can_write: bool = False,
) -> dict[str, object]:
    if scope_authority is not None:
        fields = scope_authority.owner_fields(owner_scope)
        fields["can_manage"] = bool(fields["can_manage"]) and can_write
        return fields
    return {
        "owner_scope": owner_scope.model_dump() if owner_scope is not None else None,
        "scope_relation": "unknown",
        "can_manage": owner_scope is None and can_write,
    }


def _serialize_catalog_row(
    row: Any,
    *,
    scope_authority: KnowledgeBaseScopeAuthority | None = None,
    can_write: bool = False,
) -> dict:
    """Serialize a KB catalog row without constructing a runtime KnowledgeBase."""
    config = row["config"] if isinstance(row["config"], dict) else {}
    source_type = config.get("source_type")
    chunk_count = int(row["chunk_count"] or 0)
    document_count = int(row["document_count"] or 0)
    source_config = config.get("source_config") or {}
    website_cfg = source_config.get("website") or {}
    processing_status = get_processing_status(source_config)
    if source_type not in {"url", "website"} and row.get("has_source_inventory"):
        # The persisted job state is global; catalog processing reflects only the caller's visible originals.
        processing_status = row["visible_processing_status"]
    processing_error = website_cfg.get("processing_error")
    searchable_index_fingerprint = website_cfg.get("searchable_index_fingerprint")
    searchable_index_version = website_cfg.get("searchable_index_version")
    owner_scope = owner_scope_from_columns(
        row.get("owner_provider"),
        row.get("owner_scope_type"),
        row.get("owner_scope_id"),
    )
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "tags": config.get("tags") or [],
        "group": config.get("group"),
        "icon": config.get("icon"),
        "icon_variant": config.get("icon_variant"),
        "icon_color": config.get("icon_color"),
        "animation_type": config.get("animation_type"),
        "source_type": source_type,
        "source_paths": config.get("source_paths") if source_type in {"url", "website"} else [],
        "vector_db_type": config.get("vector_db_type"),
        "chunk_size": config.get("chunk_size"),
        "overlap_percentage": config.get("overlap_percentage"),
        "chunking_strategy": config.get("chunking_strategy"),
        "embedding_model": config.get("embedding_model"),
        "enrichment_schema": config.get("enrichment_schema"),
        "contextual_model": config.get("contextual_model"),
        "contextual_mode": config.get("contextual_mode"),
        "contextual_batch_size": config.get("contextual_batch_size"),
        "context_max_chars": config.get("context_max_chars"),
        "multi_vector_fields": config.get("multi_vector_fields"),
        "default_title_alpha": config.get("default_title_alpha"),
        "default_field_alphas": config.get("default_field_alphas"),
        "reranker_model": config.get("reranker_model"),
        "reranker_top_n": config.get("reranker_top_n"),
        "query_processor_config": config.get("query_processor_config"),
        "source_config": config.get("source_config"),
        "processing_status": processing_status,
        "processing_error": processing_error,
        "requires_refresh": bool(website_cfg.get("needs_refresh")) if source_type == "website" else False,
        "refresh_required_settings": list(website_cfg.get("refresh_required_settings") or []),
        "requires_reindex": bool(source_config.get("needs_reindex")),
        "searchable_index_fingerprint": searchable_index_fingerprint,
        "searchable_index_version": searchable_index_version,
        "file_count": int(row["file_count"]),
        "document_count": document_count,
        "chunk_count": chunk_count,
        "index_state": "empty" if row["source_index_empty"] else "ready",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "enrichment_completed_at": (
            row["enrichment_completed_at"].isoformat() if row["enrichment_completed_at"] else None
        ),
        "is_public": row["is_public"],
        "created_by_user_id": row["created_by_user_id"],
        "available": bool(row["available"]),
        **_owner_projection(owner_scope, scope_authority=scope_authority, can_write=can_write),
        "capabilities": {
            "search_types": ["semantic", "keyword", "hybrid"],
            "features": {
                "reranking": bool(config.get("reranker_model")),
                "query_expansion": True,
                "hyde": True,
                "surrounding_chunks": True,
                "llm_metadata_enrichment": bool(config.get("enrichment_schema")),
                "contextual_retrieval": bool(config.get("contextual_model")),
                "multi_vector": bool(config.get("multi_vector_fields")),
            },
        },
    }


@router.get("/{id}")
async def get_knowledge_base(
    request: Request,
    id: Annotated[str, Path()],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> dict[str, Any]:
    kb = await get_authorized_kb_from_database(id, current_user, request=request, management=True)
    owner_scope_path = await knowledge_base_owner_scope_path(request, current_user)
    scope_authority = (
        KnowledgeBaseScopeAuthority(selected_path=owner_scope_path) if owner_scope_path is not None else None
    )
    decisions = runtime_resource_decisions(current_user)
    denied_files = [
        identifier
        for (kind, identifier), decision in decisions.items()
        if kind == "managed_file" and decision.enabled is False
    ]
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = await read_catalog_rows(
            session,
            where_clause="WHERE k.id = :kb_id AND (k.is_active = true OR k.source_index_empty = true)",
            params={"kb_id": kb.id, "limit": 1, "offset": 0, "denied_files": denied_files},
            include_stats=True,
        )
    if not rows:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
    row = rows[0]
    info = _serialize_catalog_row(
        row, scope_authority=scope_authority, can_write=await can_write_knowledge_base(kb, current_user)
    )
    agents_map = visible_agent_associations(await db.get_agent_names_by_kb([kb.id]), principal=current_user)
    info.update(
        agents=agents_map[kb.id],
        processing_stats={
            "total_files": info["file_count"],
            "total_chunks": info["chunk_count"],
            "total_characters": int(row["total_characters"]),
            "total_words": int(row["total_words"]),
            "avg_chunk_size": float(row["average_chunk_size"]),
        },
    )
    return info
