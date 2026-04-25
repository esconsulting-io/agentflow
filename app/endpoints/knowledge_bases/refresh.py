from fastapi import Depends, HTTPException, Path  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_kb_from_database
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.utils.datetime_utils import utc_now_naive


@router.post("/{id}/refresh")
async def refresh_knowledge_base(
    id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
):
    kb = await get_kb_from_database(id)

    if kb.source_type == "website":
        if not kb.source_paths:
            raise HTTPException(status_code=400, detail="Website knowledge base has no source URL configured")

        if not kb._initialized:
            # Skip initialize()'s implicit crawl — build_or_load(force_rebuild=True)
            # below performs a single fresh crawl. Without this, an uninitialized
            # website KB would crawl twice on the first refresh.
            await kb.initialize(load_source=False)

        existing_document_ids: set[str] = set()
        if kb.vector_db_type == "pgvector":
            for document in await kb.vector_db.list_documents():
                document_id = document.get("document_id")
                if document_id:
                    existing_document_ids.add(document_id)

        indexed_document_ids = await kb.build_or_load(force_rebuild=True)
        if not indexed_document_ids:
            raise HTTPException(
                status_code=502,
                detail="Website recrawl produced no documents; existing index preserved",
            )

        source = getattr(kb, "_source", None)
        crawl_errors = list(getattr(source, "crawl_errors", []) or [])
        website_config = dict((kb.source_config or {}).get("website") or {})
        deleted = 0
        if crawl_errors:
            logger.warning(
                f"Website KB '{id}' recrawl completed with {len(crawl_errors)} page/link errors; "
                "preserving existing documents that were not seen during this crawl."
            )
        else:
            stale_document_ids = existing_document_ids - indexed_document_ids
            for document_id in stale_document_ids:
                deleted += await kb.vector_db.delete_document_chunks(document_id)

        # A non-empty indexed_document_ids means the recrawl produced a usable
        # index, so clear needs_refresh even on partial errors. Otherwise a
        # single transient page failure after a settings change would leave
        # the KB permanently 409-blocked from search.
        if website_config.get("needs_refresh"):
            website_config["needs_refresh"] = False
            kb.source_config = {**(kb.source_config or {}), "website": website_config}

        stats = await kb.get_stats()
        kb.updated_at = utc_now_naive()
        if not getattr(kb, "_tenant", None):
            kb._tenant = current_user.tenant_name
        await kb.save_to_database()

        result = {
            "message": f"Knowledge base '{id}' website recrawl completed",
            "name": kb.name,
            "deleted_chunks": deleted,
            "crawl_errors": len(crawl_errors),
            "requires_refresh": bool(website_config.get("needs_refresh")),
            "total_chunks": stats.get("total_chunks", 0),
            "status": "completed",
        }
        logger.info(f"Recrawled website KB '{id}': {result}")
        return result

    # Refresh from S3 incrementally
    if not (hasattr(kb, "_db_backed") and kb._db_backed):
        raise HTTPException(
            status_code=400,
            detail="Knowledge base is not database-backed. Only PGVector KBs with S3 storage support refresh.",
        )

    logger.info(f"Refreshing PGVector KB '{kb.name}' from S3 incrementally")
    refresh_result = await kb.refresh_from_s3()

    kb.updated_at = utc_now_naive()

    result = {
        "message": f"Knowledge base '{id}' refresh completed",
        "name": kb.name,
        "added": refresh_result.get("added", 0),
        "updated": refresh_result.get("updated", 0),
        "skipped": refresh_result.get("skipped", 0),
        "errors": refresh_result.get("errors", 0),
        "total_chunks": refresh_result.get("total_chunks", 0),
        "status": "completed",
    }
    logger.info(f"Refreshed PGVector KB '{id}' incrementally: {refresh_result}")
    return result


@router.post("/{id}/documents/{document_id}/refresh")
async def refresh_single_document(
    id: str = Path(..., description="Knowledge base ID"),
    document_id: str = Path(..., description="Document ID to refresh"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Refresh a single document in a knowledge base.

    Only works for PGVector KBs with S3 storage. Downloads the file,
    checks if it changed, and re-processes only if needed.
    """
    kb = await get_kb_from_database(id)
    if not kb:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")

    if kb.vector_db_type != "pgvector":
        raise HTTPException(
            status_code=400, detail="Single document refresh only supported for PGVector knowledge bases"
        )

    if not (hasattr(kb, "_db_backed") and kb._db_backed):
        raise HTTPException(status_code=400, detail="Knowledge base is not database-backed")

    # Get document info to find S3 key
    doc_info = await kb.vector_db.get_document_info(document_id)
    if not doc_info:
        raise HTTPException(status_code=404, detail=f"Document '{document_id}' not found in knowledge base")

    s3_key = doc_info.get("s3_key")
    if not s3_key:
        raise HTTPException(status_code=400, detail=f"Document '{document_id}' has no S3 key")

    # Process the file
    logger.info(f"Refreshing document '{document_id}' from S3 key: {s3_key}")
    result = await kb.process_file_incrementally(s3_key, force_reprocess=False)

    return {
        "message": f"Document '{document_id}' refresh completed",
        "kb_name": kb.name,
        "document_id": document_id,
        "status": result.get("status"),
        "chunk_count": result.get("chunk_count", 0),
        "file_hash": result.get("file_hash"),
    }
