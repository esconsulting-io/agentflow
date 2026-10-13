from typing import Any

from fastapi import Depends, Path, Query, Request  # type: ignore
from sqlalchemy import text

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.file_metadata import (
    derive_document_file_type,
    derive_document_viewer_media_type,
    first_document_metadata_int,
    get_document_filename,
    resolve_document_size_bytes,
)
from app.endpoints.knowledge_bases.helpers import (
    can_write_knowledge_base,
    ensure_kb_connected,
    get_authorized_kb_from_database,
    knowledge_base_access_predicate,
    knowledge_base_owner_scope_path,
    selected_knowledge_base_scope_path,
)
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseDocumentResponse
from app.endpoints.principal_guards import is_tenant_admin_user_principal, require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.connection import get_database
from framework.execution.scoped_runtime import (
    runtime_effective_resources,
    runtime_managed_file_is_enabled,
    runtime_resource_is_enabled,
    runtime_resource_type_is_governed,
)
from framework.knowledge.document_source import (
    build_knowledge_base_viewer_locator,
    document_viewer_is_addressable,
    resolve_document_source_type,
)
from framework.knowledge.scope_policy import (
    KnowledgeBaseScopeAuthority,
    owner_scope_from_columns,
    scope_refs_from_runtime_path,
)
from framework.services.scoped_config_effective_service import ScopedConfigEffectiveService
from framework.utils.file_utils import get_file_metadata

LEGACY_ESTIMATED_CHARS_PER_CHUNK = 500


def _estimate_document_characters(doc: dict, *, size_bytes: int) -> int:
    indexed_size = first_document_metadata_int(
        doc,
        "indexed_size_bytes",
        "content_size_bytes",
        allow_zero=False,
    )
    if indexed_size is not None:
        return indexed_size

    content_type = str(doc.get("content_type") or "").lower()
    source_type = str(doc.get("source_type") or "").lower()
    if size_bytes > 0 and (
        content_type.startswith("text/")
        or "html" in content_type
        or source_type in {"html", "markdown", "text", "url", "website"}
    ):
        return size_bytes

    chunk_count = first_document_metadata_int(doc, "chunk_count") or 0
    return chunk_count * LEGACY_ESTIMATED_CHARS_PER_CHUNK


@router.get("")
async def list_knowledge_bases(
    request: Request,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    include_unavailable: bool = Query(False, description="Include globally unavailable knowledge bases"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    search: str | None = Query(None, max_length=255),
):
    selected_scope_path = await selected_knowledge_base_scope_path(request, current_user)
    scoped_kb_ids: list[str] | None = None
    owner_scope_path = selected_scope_path
    if selected_scope_path is not None:
        effective = await ScopedConfigEffectiveService().get_effective_config(
            provider=selected_scope_path[0].provider,
            path=selected_scope_path,
        )
        scoped_kb_ids = [
            binding.resource_id
            for binding in effective.effective_resource_bindings
            if binding.resource_type == "knowledge_base"
        ]
    elif runtime_resource_type_is_governed(current_user, resource_type="knowledge_base"):
        scoped_kb_ids = runtime_effective_resources(current_user).knowledge_bases or []
        owner_scope_path = scope_refs_from_runtime_path(current_user.runtime_scope_path)

    if include_unavailable:
        await require_tenant_admin_principal(
            current_user,
            detail="Tenant admin permission required to list unavailable knowledge bases.",
        )
    db = await get_database()
    is_tenant_admin = await is_tenant_admin_user_principal(
        current_user,
        detail="Tenant admin permission required to manage knowledge bases.",
    )
    async with db.async_session_factory() as session:
        where_clause = "WHERE k.is_active = true"
        if not include_unavailable:
            where_clause += " AND k.available = true"
        params: dict[str, object] = {"limit": limit, "offset": offset}
        if scoped_kb_ids is not None:
            params["scoped_kb_ids"] = scoped_kb_ids
            where_clause += " AND k.id::text = ANY(CAST(:scoped_kb_ids AS text[]))"
        if owner_scope_path is not None:
            owner_clauses: list[str] = []
            for index, owner in enumerate(owner_scope_path):
                params[f"owner_provider_{index}"] = owner.provider
                params[f"owner_scope_type_{index}"] = owner.scope_type
                params[f"owner_scope_id_{index}"] = owner.scope_id
                owner_clauses.append(
                    f"(k.owner_provider = :owner_provider_{index} "
                    f"AND k.owner_scope_type = :owner_scope_type_{index} "
                    f"AND k.owner_scope_id = :owner_scope_id_{index})"
                )
            where_clause += f" AND ({' OR '.join(owner_clauses) if owner_clauses else 'false'})"
        else:
            # No verified selection addresses only the legacy ownerless
            # namespace; scoped rows must never become tenant-wide by omission.
            where_clause += " AND k.owner_provider IS NULL AND k.owner_scope_type IS NULL AND k.owner_scope_id IS NULL"
        if include_unavailable:
            access_clause, access_params = "", {}
        else:
            access_clause, access_params = await knowledge_base_access_predicate(current_user)
        where_clause += access_clause
        params.update(access_params)
        if search:
            # Escape `\`, `%`, and `_` so user input matches as a literal
            # substring; otherwise a search for `100%` would ILIKE-match
            # "100" followed by any string and `a_b` would match any
            # three-char span starting `a` ending `b`.
            escaped_search = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where_clause += " AND (k.name ILIKE :search OR k.description ILIKE :search)"
            params["search"] = f"%{escaped_search}%"
        result = await session.execute(
            # ``where_clause`` is assembled only from fixed SQL fragments above;
            # user search text is bound through ``:search``.
            # ``k.id`` breaks ``created_at`` ties (system KBs are seeded in one
            # transaction) so LIMIT/OFFSET pages stay stable and disjoint.
            # codeql[py/sql-injection]
            text(
                f"""
                WITH selected_kbs AS MATERIALIZED (
                    SELECT
                    k.id,
                    k.name,
                    k.description,
                    k.config,
                    k.is_public,
                    k.created_by_user_id,
                    k.created_at,
                    k.updated_at,
                    k.enrichment_completed_at,
                    k.available,
                    k.owner_provider,
                    k.owner_scope_type,
                    k.owner_scope_id
                    FROM knowledge_bases k
                    {where_clause}
                    ORDER BY k.created_at DESC, k.id DESC
                    LIMIT :limit OFFSET :offset
                )
                SELECT
                    k.id::text AS id,
                    k.name,
                    k.description,
                    k.config,
                    k.is_public,
                    k.created_by_user_id,
                    k.created_at,
                    k.updated_at,
                    k.enrichment_completed_at,
                    k.available,
                    k.owner_provider,
                    k.owner_scope_type,
                    k.owner_scope_id,
                    counts.chunk_count,
                    counts.document_count
                FROM selected_kbs k
                CROSS JOIN LATERAL (
                    SELECT COUNT(*) AS chunk_count, COUNT(DISTINCT d.document_id) AS document_count
                    FROM kb_documents d
                    WHERE d.kb_id = k.id
                ) counts
                ORDER BY k.created_at DESC, k.id DESC
                """
            ),
            params,
        )
        rows = result.mappings().all()

    scope_authority = (
        KnowledgeBaseScopeAuthority(selected_path=owner_scope_path) if owner_scope_path is not None else None
    )
    kb_info_list = [
        info
        for row in rows
        if runtime_resource_is_enabled(
            current_user,
            resource_type="knowledge_base",
            resource_name=str(row["name"]),
            resource_id=str(row["id"]),
        )
        for info in [
            _serialize_catalog_row(
                row,
                scope_authority=scope_authority,
                can_write=(row["created_by_user_id"] == current_user.user_id or is_tenant_admin),
            )
        ]
    ]

    kb_id_list = [info["id"] for info in kb_info_list]
    agents_map = await db.get_agent_names_by_kb(kb_id_list)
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
    processing_status = website_cfg.get("processing_status") if source_type == "website" else "completed"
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
        "file_count": document_count,
        "document_count": document_count,
        "chunk_count": chunk_count,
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
    id: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    kb = await get_authorized_kb_from_database(id, current_user, request=request)
    await ensure_kb_connected(kb)
    kb_info = kb.to_dict()
    owner_scope_path = await knowledge_base_owner_scope_path(request, current_user)
    scope_authority = (
        KnowledgeBaseScopeAuthority(selected_path=owner_scope_path) if owner_scope_path is not None else None
    )
    kb_info.update(
        _owner_projection(
            getattr(kb, "owner_scope", None),
            scope_authority=scope_authority,
            can_write=await can_write_knowledge_base(kb, current_user),
        )
    )
    kb_stats = await kb.get_stats()

    files_data: list[dict] = []
    total_characters = 0

    if kb.vector_db_type == "pgvector" and kb._initialized:
        try:
            documents = await kb.vector_db.list_documents()
            for doc in documents:
                filename = get_document_filename(doc)
                document_id = str(doc.get("document_id") or doc.get("source_file") or filename)
                if not runtime_managed_file_is_enabled(
                    current_user,
                    kb_id=str(kb.id),
                    document_id=document_id,
                    resource_name=filename,
                ):
                    continue
                size_bytes = resolve_document_size_bytes(doc)
                filepath = doc.get("source_file") or doc.get("document_id") or filename
                document_metadata = {**doc, "source_file": filepath, "document_id": document_id}
                viewer_locator = (
                    build_knowledge_base_viewer_locator(str(kb.id), str(document_id))
                    if document_viewer_is_addressable(document_metadata, default_source_type=kb.source_type)
                    else None
                )
                file_data = {
                    "filename": filename,
                    "display_name": filename,
                    "filepath": filepath,
                    "document_id": document_id,
                    "s3_key": doc.get("s3_key"),
                    "file_hash": doc.get("file_hash"),
                    "chunk_count": doc.get("chunk_count", 0),
                    "size_bytes": size_bytes,
                    "file_type": derive_document_file_type(
                        filename,
                        document_metadata,
                        default_source_type=kb.source_type,
                    ),
                    "media_type": derive_document_viewer_media_type(
                        filename,
                        document_metadata,
                        default_source_type=kb.source_type,
                    ),
                }
                if viewer_locator is not None:
                    file_data["viewer_locator"] = viewer_locator
                source_type = resolve_document_source_type(document_metadata, default_source_type=kb.source_type)
                if source_type:
                    file_data["source_type"] = source_type
                KnowledgeBaseDocumentResponse.model_validate(file_data)
                files_data.append(file_data)
                total_characters += _estimate_document_characters(
                    doc,
                    size_bytes=size_bytes,
                )
        except (RuntimeError, OSError) as e:
            logger.error(f"Error getting files from PGVector for KB '{id}': {e}", exc_info=True)
    else:
        for file_path in kb.source_paths:
            try:
                file_result = get_file_metadata(file_path)
            except OSError as e:
                logger.warning(f"Could not get file info for '{file_path}': {e}")
                continue
            size_bytes = file_result.get("size_bytes", 0)
            source_file = str(file_result.get("filepath") or file_path)
            document_id = str(file_result.get("document_id") or source_file)
            if not runtime_managed_file_is_enabled(
                current_user,
                kb_id=str(kb.id),
                document_id=document_id,
                resource_name=source_file.rsplit("/", 1)[-1],
            ):
                continue
            document_metadata = {**file_result, "source_file": source_file, "document_id": document_id}
            filename = get_document_filename(document_metadata)
            file_result = {
                **file_result,
                "filename": filename,
                "display_name": filename,
                "document_id": document_id,
                "file_type": derive_document_file_type(
                    filename,
                    document_metadata,
                    default_source_type=kb.source_type,
                ),
                "media_type": derive_document_viewer_media_type(
                    filename,
                    document_metadata,
                    default_source_type=kb.source_type,
                ),
            }
            if document_viewer_is_addressable(document_metadata, default_source_type=kb.source_type):
                file_result["viewer_locator"] = build_knowledge_base_viewer_locator(str(kb.id), document_id)
            source_type = resolve_document_source_type(document_metadata, default_source_type=kb.source_type)
            if source_type:
                file_result["source_type"] = source_type
            KnowledgeBaseDocumentResponse.model_validate(file_result)
            files_data.append(file_result)
            total_characters += size_bytes

    total_chunks = kb_stats["total_chunks"]
    db = await get_database()
    agents_map = await db.get_agent_names_by_kb([kb.id])

    kb_info.pop("defaults", None)
    kb_info.update(
        {
            "id": kb.id,
            "file_count": len(files_data),
            "chunk_count": total_chunks,
            "created_at": kb_stats["created_at"],
            "updated_at": kb_stats["updated_at"],
            "agents": agents_map.get(kb.id, []),
            "files": files_data,
            "processing_stats": {
                "total_files": len(files_data),
                "total_chunks": total_chunks,
                "total_characters": total_characters,
                "total_words": total_characters // 5,
                "avg_chunk_size": kb.chunk_size,
            },
            "is_public": kb.is_public,
            "created_by_user_id": kb.created_by_user_id,
        }
    )

    return kb_info
