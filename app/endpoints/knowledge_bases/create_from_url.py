"""
KB Creation from URL Crawling

Focused endpoint for creating knowledge bases from website URLs.
Crawls websites and extracts content for indexing.
"""

import asyncio
import contextlib

from fastapi import BackgroundTasks, Depends, Form, HTTPException, Response
import sqlalchemy as sa

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.processors import (
    assign_kb_to_main_agent,
    create_kb_instance,
    parse_field_alphas,
    parse_json_field,
    parse_multi_vector_fields,
    parse_url_patterns,
    register_kb_in_registry,
    resolve_overlap_percentage,
    validate_kb_config,
    validate_website_crawl_config,
)
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseUrlCreateResponse
from app.middleware.auth0_middleware import Auth0User, get_current_user
from config.settings import DEFAULT_CHUNK_CONTEXT_MODEL
from framework.knowledge.constants import DEFAULT_CHUNK_SIZE
from framework.knowledge.sources.url_safety import UnsafeUrlError, assert_url_fetch_allowed

_BACKGROUND_STATUS_SAVE_ATTEMPTS = 3


async def _delete_failed_kb_record(
    kb_id: str,
    *,
    kb_name: str | None = None,
    tenant_name: str | None = None,
) -> None:
    """Remove KB artifacts created before synchronous URL ingestion failed safety validation."""
    from framework.database.connection import get_async_session
    from framework.database.migration_models import KnowledgeBaseModel

    if kb_name:
        from framework.knowledge import kb_registry

        with contextlib.suppress(Exception):
            kb_registry.unregister(kb_id=kb_id, kb_name=kb_name)

    async with get_async_session() as session:
        await session.execute(sa.text("DELETE FROM kb_documents WHERE kb_id = :kb_id"), {"kb_id": kb_id})
        await session.execute(
            sa.text("DELETE FROM agent_knowledge_bases WHERE knowledge_base_id = CAST(:kb_id AS uuid)"),
            {"kb_id": kb_id},
        )
        await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_id))
        await session.commit()

    if tenant_name:
        try:
            from framework.services.s3_service import get_s3_service

            deleted = await get_s3_service(tenant_name).delete_kb_files(kb_id)
            if deleted:
                logger.info(f"Deleted {deleted} S3 files for failed URL KB '{kb_id}'")
        except (ConnectionError, TimeoutError, OSError, ValueError, TypeError, RuntimeError) as e:
            logger.warning(f"Could not delete S3 files for failed URL KB '{kb_id}': {e}")

    if kb_name:
        try:
            from framework.utils.file_utils import cleanup_kb_data

            await cleanup_kb_data(kb_name)
        except (OSError, ValueError, TypeError, RuntimeError) as e:
            logger.warning(f"Could not clean local files for failed URL KB '{kb_name}': {e}")

    if tenant_name:
        from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache

        invalidate_tenant_prompt_block_cache(tenant_name)


async def _mark_website_processing_status(kb, status: str, error: str | None = None) -> None:  # noqa: ANN001
    previous_source_config = getattr(kb, "source_config", None)
    source_config = dict(previous_source_config or {})
    website_config = dict(source_config.get("website") or {})
    website_config["processing_status"] = status
    if error:
        website_config["processing_error"] = error
    else:
        website_config.pop("processing_error", None)
    source_config["website"] = website_config
    kb.source_config = source_config
    try:
        await kb.save_to_database()
    except Exception:
        kb.source_config = previous_source_config
        raise


async def _save_website_processing_status_best_effort(kb, status: str, error: str | None = None) -> bool:  # noqa: ANN001
    attempt = 1
    while True:
        try:
            await _mark_website_processing_status(kb, status, error)
            return True
        except Exception as e:  # noqa: BLE001 — background task should keep post-processing moving
            if attempt == _BACKGROUND_STATUS_SAVE_ATTEMPTS:
                logger.error(
                    f"Could not mark background URL KB '{kb.name}' as {status} after "
                    f"{_BACKGROUND_STATUS_SAVE_ATTEMPTS} attempts: {e}",
                    exc_info=True,
                )
                return False

            logger.warning(f"Retrying background URL KB '{kb.name}' status update to {status} after error: {e}")
            await asyncio.sleep(0.2 * attempt)
            attempt += 1


async def _process_url_kb_in_background(kb, tenant_name: str) -> None:  # noqa: ANN001
    from framework.database.connection import tenant_context

    async with tenant_context(tenant_name):
        try:
            await _mark_website_processing_status(kb, "processing")
            await kb.initialize()
        except UnsafeUrlError as e:
            logger.warning(f"Background URL KB '{kb.name}' rejected during crawl: {e}")
            try:
                await _delete_failed_kb_record(kb.id, kb_name=kb.name, tenant_name=tenant_name)
            except Exception as cleanup_error:  # noqa: BLE001 — leave a visible failed row if cleanup breaks
                logger.error(
                    f"Could not clean up rejected background URL KB '{kb.name}': {cleanup_error}",
                    exc_info=True,
                )
                await _save_website_processing_status_best_effort(kb, "failed", str(e))
        except Exception as e:  # noqa: BLE001 — background task must persist failure state
            logger.error(f"Background URL KB '{kb.name}' failed: {e}", exc_info=True)
            await _save_website_processing_status_best_effort(kb, "failed", str(e))
        else:
            if not await _save_website_processing_status_best_effort(kb, "completed"):
                logger.error(
                    f"Background URL KB '{kb.name}' indexed successfully but could not persist completed status"
                )
                return
            try:
                await register_kb_in_registry(kb)
                await assign_kb_to_main_agent(kb.id)

                from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache

                invalidate_tenant_prompt_block_cache(tenant_name)
            except Exception as e:  # noqa: BLE001 — post-crawl wiring is best-effort
                logger.error(f"Background URL KB '{kb.name}' post-processing failed: {e}", exc_info=True)
            logger.info(f"Background URL KB '{kb.name}' completed")


@router.post("/create-from-url", status_code=201, response_model=KnowledgeBaseUrlCreateResponse)
async def create_kb_from_url(
    background_tasks: BackgroundTasks,
    response: Response,
    # Basic configuration
    name: str = Form(...),
    description: str = Form(""),
    website_url: str = Form(...),
    tags: str = Form(""),
    group: str = Form("Knowledge Bases"),
    # Appearance
    icon: str | None = Form(None),
    icon_color: str | None = Form(None),
    animation_type: str | None = Form(None),
    # Chunking configuration
    chunk_size: int = Form(DEFAULT_CHUNK_SIZE),
    overlap_percentage: float = Form(0.125),
    chunk_overlap: int | None = Form(None),
    chunking_strategy: str | None = Form("html"),
    # Vector DB configuration
    vector_db_type: str = Form("pgvector"),
    # Website crawling configuration
    max_crawl_depth: int = Form(3),
    max_crawl_pages: int = Form(20),
    crawl_delay: float = Form(1.0),
    exclude_patterns: str | None = Form(None),
    include_patterns: str | None = Form(None),
    async_processing: bool = Form(False),
    # Advanced features
    enable_llm_enrichment: bool = Form(True),
    enrichment_schema: str | None = Form(None),
    chunk_context_model: str | None = Form(DEFAULT_CHUNK_CONTEXT_MODEL),
    reranker_model: str | None = Form(None),
    multi_vector_fields: str | None = Form(None),
    kb_metadata: str | None = Form(None),
    # Multi-vector weights
    default_title_alpha: float | None = Form(None),
    default_field_alphas: str | None = Form(None),
    # Auth - needed for tenant-scoped operations
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Create knowledge base from website URL.

    Crawls website starting from the provided URL and indexes all discovered pages.

    Features:
    - Intelligent crawling with depth limits
    - Pattern-based inclusion/exclusion
    - Respectful delays between requests
    - Automatic HTML structure extraction

    Returns KB immediately with crawling happening synchronously (websites are typically fast).
    """
    try:
        # Validate URL format
        if not website_url or not website_url.strip():
            raise HTTPException(status_code=400, detail="website_url is required")

        try:
            website_url = await assert_url_fetch_allowed(website_url)
        except UnsafeUrlError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        overlap_percentage = resolve_overlap_percentage(
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            chunk_overlap=chunk_overlap,
        )
        validate_website_crawl_config(max_crawl_depth, max_crawl_pages, crawl_delay)
        exclude_list = parse_url_patterns(exclude_patterns, "exclude_patterns")
        include_list = parse_url_patterns(include_patterns, "include_patterns")

        # Parse cheap request-shape fields before any database-backed validation.
        tags_list = [tag.strip() for tag in tags.split(",") if tag.strip()] if tags else []
        kb_meta = parse_json_field(kb_metadata, "kb_metadata")
        parsed_enrichment_schema = (
            parse_json_field(enrichment_schema, "enrichment_schema") if enable_llm_enrichment else None
        )
        fields_list = parse_multi_vector_fields(multi_vector_fields)
        default_field_alphas_map = parse_field_alphas(default_field_alphas)

        # Validate configuration
        await validate_kb_config(
            name=name,
            description=description,
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            vector_db_type=vector_db_type,
            chunking_strategy=chunking_strategy,
        )

        # Create KB instance
        kb = create_kb_instance(
            name=name,
            description=description,
            source_paths=[website_url],
            source_type="website",
            # Chunk context
            chunk_context_model=chunk_context_model,
            # Basic config
            tags_list=tags_list,
            group=group,
            icon=icon,
            icon_color=icon_color,
            animation_type=animation_type,
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            chunking_strategy=chunking_strategy,
            vector_db_type=vector_db_type,
            kb_meta=kb_meta,
            # Enrichment
            enrichment_schema=parsed_enrichment_schema,
            # Multi-vector
            multi_vector_fields=fields_list,
            default_title_alpha=default_title_alpha,
            default_field_alphas_map=default_field_alphas_map,
            # Reranking
            reranker_model=reranker_model,
            is_public=True,
            created_by_user_id=current_user.auth0_user_id,
            tenant=current_user.tenant_name,
            # Source-specific knobs live under source_config[<source_type>].
            source_config={
                "website": {
                    "max_crawl_depth": max_crawl_depth,
                    "max_crawl_pages": max_crawl_pages,
                    "crawl_delay": crawl_delay,
                    "exclude_patterns": exclude_list,
                    "include_patterns": include_list,
                }
            },
        )

        if async_processing:
            kb.source_config = {
                **(kb.source_config or {}),
                "website": {
                    **((kb.source_config or {}).get("website") or {}),
                    "processing_status": "queued",
                },
            }
            await kb.save_to_database()
            background_tasks.add_task(_process_url_kb_in_background, kb, current_user.tenant_name)
            response.status_code = 202
            logger.info(f"Queued KB '{name}' website crawl in background: {website_url}")
            return {
                "message": f"Knowledge base '{name}' queued for website crawling",
                "id": kb.id,
                "name": name,
                "website_url": website_url,
                "pages_crawled": 0,
                "status": "processing",
                "configuration": kb.to_dict(),
                "source_type": "website",
            }

        # Process synchronously by default so the caller gets a fully indexed KB.
        try:
            await kb.save_to_database()
            await kb.initialize()
        except UnsafeUrlError as e:
            await _delete_failed_kb_record(
                kb.id,
                kb_name=kb.name,
                tenant_name=current_user.tenant_name,
            )
            raise HTTPException(status_code=400, detail=str(e)) from e

        # Register in runtime registry and assign to MainAgent
        await register_kb_in_registry(kb)
        await assign_kb_to_main_agent(kb.id)
        from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache

        invalidate_tenant_prompt_block_cache(current_user.tenant_name)

        logger.info(f"Created KB '{name}' from website: {website_url}")

        # Get stats for response
        stats = await kb.get_stats()

        return {
            "message": f"Knowledge base '{name}' created from website",
            "id": kb.id,
            "name": name,
            "website_url": website_url,
            "pages_crawled": stats.get("total_documents", 0),
            "status": "completed",
            "configuration": kb.to_dict(),
            "source_type": "website",
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating KB '{name}' from URL: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Error creating knowledge base from URL") from e
