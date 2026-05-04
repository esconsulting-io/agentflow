import asyncio
from typing import Any
import uuid as _uuid

from fastapi import Depends, HTTPException, Path, Query  # type: ignore
from sqlalchemy import text

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import (
    ensure_kb_connected,
    get_authorized_kb_from_database,
    knowledge_base_access_predicate,
)
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.database.connection import get_database


async def _get_agents_by_kb(kb_ids: list[str]) -> dict[str, list[str]]:
    """Return {kb_id: [agent_name, ...]} from agent_knowledge_bases + agents tables."""
    if not kb_ids:
        return {}

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            text(
                "SELECT ak.knowledge_base_id::text, a.name "
                "FROM agent_knowledge_bases ak JOIN agents a ON ak.agent_id = a.id "
                "WHERE ak.is_active = true AND a.is_active = true "
                "AND ak.knowledge_base_id = ANY(:kb_ids)"
            ),
            {"kb_ids": [_uuid.UUID(kid) for kid in kb_ids]},
        )
        rows = result.all()

    mapping: dict[str, list[str]] = {}
    for kb_id_str, agent_name in rows:
        mapping.setdefault(kb_id_str, []).append(agent_name)
    return mapping


@router.get("")
async def list_knowledge_bases(
    current_user: Auth0User = Depends(get_current_user),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    search: str | None = Query(None, max_length=255),
):
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            where_clause = "WHERE k.is_active = true"
            params: dict[str, object] = {"limit": limit, "offset": offset}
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
                text(
                    f"""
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
                        COUNT(d.id) AS chunk_count,
                        COUNT(DISTINCT d.document_id) AS document_count
                    FROM knowledge_bases k
                    LEFT JOIN kb_documents d ON d.kb_id = k.id
                    {where_clause}
                    GROUP BY
                        k.id, k.name, k.description, k.config, k.is_public,
                        k.created_by_user_id, k.created_at, k.updated_at, k.enrichment_completed_at
                    ORDER BY k.created_at DESC
                    LIMIT :limit OFFSET :offset
                    """
                ),
                params,
            )
            rows = result.mappings().all()

        kb_info_list = [_serialize_catalog_row(row) for row in rows]

        agents_map = await _get_agents_by_kb([info["id"] for info in kb_info_list])
        for info in kb_info_list:
            info["agents"] = agents_map.get(info["id"], [])

        logger.info(f"Returning {len(kb_info_list)} knowledge bases")
        return kb_info_list
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing knowledge bases: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Error listing knowledge bases") from e


def _serialize_catalog_row(row: Any) -> dict:
    """Serialize a KB catalog row without constructing a runtime KnowledgeBase."""
    config = row["config"] if isinstance(row["config"], dict) else {}
    source_type = config.get("source_type")
    chunk_count = int(row["chunk_count"] or 0)
    document_count = int(row["document_count"] or 0)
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
async def get_knowledge_base(id: str = Path(...), current_user: Auth0User = Depends(get_current_user)):
    try:
        kb = await get_authorized_kb_from_database(id, current_user)
        await ensure_kb_connected(kb)
        kb_info = kb.to_dict()
        kb_stats = await kb.get_stats()

        files_data: list[dict] = []
        total_size = 0

        if kb.vector_db_type == "pgvector" and kb._initialized:
            try:
                from pathlib import Path as PathLibPath

                documents = await kb.vector_db.list_documents()
                for doc in documents:
                    filename = PathLibPath(doc["source_file"]).name if doc["source_file"] else doc["document_id"]
                    files_data.append(
                        {
                            "filename": filename,
                            "filepath": doc["source_file"] or doc["document_id"],
                            "document_id": doc["document_id"],
                            "s3_key": doc.get("s3_key"),
                            "file_hash": doc.get("file_hash"),
                            "chunk_count": doc.get("chunk_count", 0),
                            "size_bytes": 0,
                        }
                    )
                    total_size += doc.get("chunk_count", 0) * 500
            except (RuntimeError, OSError) as e:
                logger.error(f"Error getting files from PGVector for KB '{id}': {e}", exc_info=True)
        else:
            from framework.utils.file_utils import get_file_metadata

            file_results = await asyncio.gather(
                *(get_file_metadata(fp) for fp in kb.source_paths),
                return_exceptions=True,
            )
            for file_path, file_result in zip(kb.source_paths, file_results, strict=True):
                if isinstance(file_result, Exception):
                    logger.warning(f"Could not get file info for '{file_path}': {file_result}")
                else:
                    files_data.append(file_result)
                    total_size += file_result.get("size_bytes", 0)

        total_chunks = kb_stats["total_chunks"]
        agents_map = await _get_agents_by_kb([kb.id])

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
                    "total_characters": total_size,
                    "total_words": total_size // 5,
                    "avg_chunk_size": kb.chunk_size,
                },
                "is_public": kb.is_public,
                "created_by_user_id": kb.created_by_user_id,
            }
        )

        return kb_info
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Error getting knowledge base") from e
