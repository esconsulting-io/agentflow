import json
from typing import Any

from fastapi import Depends, HTTPException, Path, Query  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_authorized_kb_from_database
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.knowledge.base import Document as KBDocument
from framework.knowledge.search_models import SearchParams


@router.get("/{id}/content")
async def browse_kb_content(
    id: str = Path(...),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    source_file: str | None = Query(None),
    flatten: bool = Query(False),
    current_user: Auth0User = Depends(get_current_user),
):
    try:
        kb = await get_authorized_kb_from_database(id, current_user)

        if not kb._initialized:
            await kb.initialize()

        try:
            documents: list[Any] = []
            total_count = 0
            vdb = kb.vector_db

            if hasattr(vdb, "doc_map") and isinstance(getattr(vdb, "doc_map", None), dict):
                all_docs = list(vdb.doc_map.values())
                if source_file:
                    all_docs = [
                        d
                        for d in all_docs
                        if source_file in d.metadata.get("source_file", "")
                        or d.metadata.get("source_file", "").endswith(source_file)
                    ]
                all_docs.sort(
                    key=lambda d: (
                        d.metadata.get("source_file", ""),
                        d.metadata.get("chunk_number", 0),
                    )
                )
                total_count = len(all_docs)
                start_idx = (page - 1) * page_size
                end_idx = start_idx + page_size
                documents = all_docs[start_idx:end_idx]

            elif hasattr(vdb, "collection") and getattr(vdb, "collection", None) is not None:
                try:
                    res = vdb.collection.get()
                    ids = res.get("ids", []) or []
                    docs = res.get("documents", []) or []
                    metas = res.get("metadatas", []) or []
                    items = []
                    for i, _id in enumerate(ids):
                        md = metas[i] or {}
                        if source_file:
                            src = md.get("source_file", "")
                            if source_file not in src and not src.endswith(source_file):
                                continue

                        items.append(KBDocument(id=_id, content=docs[i], metadata=md))
                    items.sort(
                        key=lambda d: (
                            d.metadata.get("source_file", ""),
                            d.metadata.get("chunk_number", 0),
                        )
                    )
                    total_count = len(items)
                    start_idx = (page - 1) * page_size
                    end_idx = start_idx + page_size
                    documents = items[start_idx:end_idx]
                except (RuntimeError, OSError) as e:
                    logger.error(f"Error querying Chroma for KB '{id}': {e}", exc_info=True)
                    documents = []
                    total_count = 0

            elif hasattr(vdb, "_pool"):
                try:
                    await vdb._bootstrap()
                    where_sql = ""
                    params: list[Any] = []
                    kb_id_value = getattr(vdb, "kb_id", None)
                    if kb_id_value:
                        # Cast to UUID since migration creates kb_id as UUID type but PGVectorDB passes string
                        where_sql = "kb_id = $1::uuid"
                        params.append(kb_id_value)
                    if source_file:
                        clause = "chunk_metadata->>'source_file' LIKE $${sf}$$"
                        sf_value = f"%{source_file}"
                        if where_sql:
                            where_sql = f"({where_sql}) AND ({clause.replace('$${sf}$$', f'${len(params) + 1}')} )"
                        else:
                            where_sql = clause.replace("$${sf}$$", f"${len(params) + 1}")
                        params.append(sf_value)
                    count_sql = f"SELECT COUNT(*) FROM {vdb.table_name} " + (f"WHERE {where_sql}" if where_sql else "")
                    offset = (page - 1) * page_size
                    order_sql = (
                        "COALESCE(chunk_metadata->>'source_file', ''), "
                        "CASE WHEN (chunk_metadata->>'chunk_number') ~ '^[0-9]+$' "
                        "THEN (chunk_metadata->>'chunk_number')::int ELSE 0 END, "
                        "id"
                    )
                    page_sql = (
                        f"SELECT id, content, chunk_metadata FROM {vdb.table_name} "
                        + (f"WHERE {where_sql} " if where_sql else "")
                        + "ORDER BY "
                        + order_sql
                        + " LIMIT $${limit}$$ OFFSET $${offset}$$"
                    )
                    async with vdb._pool.acquire() as conn:
                        total_count = await conn.fetchval(count_sql, *params)
                        bind_params = list(params)
                        bind_params.append(page_size)
                        limit_pos = len(bind_params)
                        bind_params.append(offset)
                        offset_pos = len(bind_params)
                        sql_final = page_sql.replace("$${limit}$$", f"${limit_pos}").replace(
                            "$${offset}$$", f"${offset_pos}"
                        )
                        rows = await conn.fetch(sql_final, *bind_params)
                        documents = []
                        for r in rows:
                            # Parse chunk_metadata if it's a string (JSONB can be returned as string by asyncpg)
                            metadata = r["chunk_metadata"] or {}
                            if isinstance(metadata, str):
                                try:
                                    metadata = json.loads(metadata)
                                except (json.JSONDecodeError, KeyError):
                                    metadata = {}
                            documents.append(
                                KBDocument(
                                    id=r["id"],
                                    content=r["content"],
                                    metadata=metadata,
                                )
                            )
                except (RuntimeError, OSError) as e:
                    logger.error(f"Error querying PGVector for KB '{id}': {e}", exc_info=True)
                    documents = []
                    total_count = 0

            else:
                params = SearchParams(limit=page_size, similarity_threshold=0.0)  # type: ignore[assignment]
                docs = await kb.search(query="*", params=params)
                documents = docs
                total_count = len(docs)

            if flatten:
                rows: list[Any] = []
                for i, chunk in enumerate(documents):
                    md = chunk.metadata or {}
                    qm = md.get("chunk_quality") or {}
                    token_count = qm.get("token_count") if isinstance(qm, dict) else None
                    if token_count is None:
                        token_count = md.get("token_count")
                    description = (
                        md.get("llm_summary") or md.get("description") or (chunk.content[:400] if chunk.content else "")
                    )
                    rows.append(
                        {
                            "source_file": md.get("source_file", "unknown"),
                            "chunk_id": getattr(chunk, "id", f"chunk_{i}"),
                            "chunk_index": md.get("chunk_number", i),
                            "description": description,
                            "token_count": token_count,
                            "language": md.get("language"),
                            "keywords": md.get("keywords"),
                            "created_date": md.get("created_date"),
                            "modified_date": md.get("modified_date"),
                        }
                    )

                content_result = {
                    "rows": rows,
                    "columns": [
                        "source_file",
                        "chunk_id",
                        "chunk_index",
                        "description",
                        "token_count",
                        "language",
                        "keywords",
                        "created_date",
                        "modified_date",
                    ],
                    "pagination": {
                        "page": page,
                        "page_size": page_size,
                        "total_pages": (total_count + page_size - 1) // page_size,
                        "total_chunks": total_count,
                        "has_next": page < (total_count + page_size - 1) // page_size,
                        "has_previous": page > 1,
                    },
                    "filter": {"source_file": source_file},
                }
            else:
                # Build chunks with all required frontend fields
                chunks_list = []
                for i, chunk in enumerate(documents):
                    content = chunk.content or ""
                    chunks_list.append(
                        {
                            "id": getattr(chunk, "id", f"chunk_{i}"),
                            "content": content,
                            "source_file": chunk.metadata.get("source_file", "unknown"),
                            "chunk_index": chunk.metadata.get("chunk_number", i),
                            "metadata": chunk.metadata,
                            "char_count": len(content),
                            "word_count": len(content.split()) if content else 0,
                        }
                    )

                # Flatten pagination to root level to match frontend ContentBrowseResponse
                total_pages = (total_count + page_size - 1) // page_size if total_count > 0 else 0
                content_result = {
                    "chunks": chunks_list,
                    "total_chunks": total_count,
                    "page": page,
                    "page_size": page_size,
                    "total_pages": total_pages,
                    "has_next": page < total_pages,
                    "has_previous": page > 1,
                    "filter": {"source_file": source_file},
                }
        except (RuntimeError, OSError) as e:
            logger.error(f"Error browsing content for KB '{id}': {e}", exc_info=True)
            content_result = {
                "chunks": [],
                "total_chunks": 0,
                "page": page,
                "page_size": page_size,
                "total_pages": 0,
                "has_next": False,
                "has_previous": False,
                "error": str(e),
            }
        logger.info(f"Returning page {page} of content for knowledge base '{id}'")
        return content_result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error browsing content for KB '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Error browsing content") from e
