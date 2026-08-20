from typing import Any

from fastapi import Depends, HTTPException, Path, Query  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_authorized_kb_from_database
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
)


@router.get("/{id}/content")
async def browse_kb_content(
    id: str = Path(...),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    source_file: str | None = Query(None),
    flatten: bool = Query(False),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    kb = await get_authorized_kb_from_database(id, current_user)

    # Only pgvector KBs are creatable or loadable; a different persisted type
    # is a corrupt row and must fail loudly instead of returning an empty page.
    if kb.vector_db_type != "pgvector":
        raise HTTPException(
            status_code=500,
            detail=f"Knowledge base '{id}' has unsupported vector_db_type '{kb.vector_db_type}'.",
        )

    denied_resource_ids = list(
        dict.fromkeys(
            runtime_denied_managed_file_document_ids(current_user, kb_id=str(kb.id))
            + runtime_denied_managed_file_names(current_user)
        )
    )
    total_count, documents = await kb.vector_db.fetch_chunk_page(
        page=page,
        page_size=page_size,
        source_file=source_file,
        denied_resource_ids=denied_resource_ids,
    )
    total_pages = (total_count + page_size - 1) // page_size
    logger.info(f"Returning page {page} of content for knowledge base '{id}'")

    if flatten:
        rows: list[dict[str, Any]] = []
        for i, chunk in enumerate(documents):
            md = chunk.metadata
            qm = md.get("chunk_quality")
            token_count = qm.get("token_count") if isinstance(qm, dict) else None
            if token_count is None:
                token_count = md.get("token_count")
            description = (
                md.get("llm_summary") or md.get("description") or (chunk.content[:400] if chunk.content else "")
            )
            rows.append(
                {
                    "source_file": md.get("source_file", "unknown"),
                    "chunk_id": chunk.id,
                    "chunk_index": md.get("chunk_number", i),
                    "description": description,
                    "token_count": token_count,
                    "language": md.get("language"),
                    "keywords": md.get("keywords"),
                    "created_date": md.get("created_date"),
                    "modified_date": md.get("modified_date"),
                }
            )

        return {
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
                "total_pages": total_pages,
                "total_chunks": total_count,
                "has_next": page < total_pages,
                "has_previous": page > 1,
            },
            "filter": {"source_file": source_file},
        }

    # Build chunks with all required frontend fields; pagination is flattened
    # to the root level to match the frontend ContentBrowseResponse shape.
    chunks_list = []
    for i, chunk in enumerate(documents):
        content = chunk.content or ""
        chunks_list.append(
            {
                "id": chunk.id,
                "content": content,
                "source_file": chunk.metadata.get("source_file", "unknown"),
                "chunk_index": chunk.metadata.get("chunk_number", i),
                "metadata": chunk.metadata,
                "char_count": len(content),
                "word_count": len(content.split()) if content else 0,
            }
        )

    return {
        "chunks": chunks_list,
        "total_chunks": total_count,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "has_next": page < total_pages,
        "has_previous": page > 1,
        "filter": {"source_file": source_file},
    }
