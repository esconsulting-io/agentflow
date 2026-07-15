"""
KB Creation from URL Crawling

Focused endpoint for creating knowledge bases from website URLs.
Crawls websites and extracts content for indexing.
"""

import contextlib

from fastapi import BackgroundTasks, Depends, Form, Header, HTTPException, Response, status
import sqlalchemy as sa

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.idempotency import require_idempotency_key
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
    validate_kb_icon_request,
    validate_website_crawl_config,
)
from app.endpoints.knowledge_bases.response_models import (
    KnowledgeBaseCreationOperationResponse,
    KnowledgeBaseUrlCreateResponse,
)
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import DEFAULT_CHUNK_CONTEXT_MODEL
from framework.knowledge.constants import DEFAULT_CHUNK_SIZE
from framework.knowledge.kb_persistence import (
    mark_website_processing_status,
    save_website_processing_status_best_effort,
)
from framework.knowledge.sources.url_safety import UnsafeUrlError, assert_url_fetch_allowed


async def _delete_failed_kb_record(
    kb_id: str,
    *,
    kb_name: str | None = None,
    tenant_name: str | None = None,
) -> None:
    """Remove KB artifacts created before background URL ingestion failed safety validation."""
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


async def _process_url_kb_in_background(kb, tenant_name: str) -> None:  # noqa: ANN001
    from framework.database.connection import tenant_context

    def _mark_failed_creation_stale() -> None:
        source_config = dict(kb.source_config or {})
        website_config = dict(source_config.get("website") or {})
        website_config["needs_refresh"] = True
        source_config["website"] = website_config
        kb.source_config = source_config

    async with tenant_context(tenant_name):
        try:
            await mark_website_processing_status(kb, "processing")
            await kb.initialize()
        except UnsafeUrlError as e:
            logger.warning(
                "Background URL knowledge-base creation rejected",
                event="knowledge_base_url_creation_rejected",
                data={"kb_id": str(kb.id), "error_type": type(e).__name__},
            )
            try:
                await _delete_failed_kb_record(kb.id, kb_name=kb.name, tenant_name=tenant_name)
            except Exception as cleanup_error:  # noqa: BLE001 — leave a visible failed row if cleanup breaks
                logger.error(
                    "Could not clean up rejected background URL knowledge base",
                    event="knowledge_base_url_cleanup_failed",
                    data={"kb_id": str(kb.id), "error_type": type(cleanup_error).__name__},
                )
                _mark_failed_creation_stale()
                await save_website_processing_status_best_effort(kb, "failed", str(e))
        except Exception as e:  # noqa: BLE001 — background task must persist failure state
            logger.error(
                "Background URL knowledge-base creation failed",
                event="knowledge_base_url_creation_failed",
                data={"kb_id": str(kb.id), "error_type": type(e).__name__},
            )
            _mark_failed_creation_stale()
            await save_website_processing_status_best_effort(kb, "failed", str(e))
        else:
            if not await save_website_processing_status_best_effort(kb, "completed"):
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
                logger.error(
                    "Background URL knowledge-base post-processing failed",
                    event="knowledge_base_url_post_processing_failed",
                    data={"kb_id": str(kb.id), "error_type": type(e).__name__},
                )
            logger.info(f"Background URL KB '{kb.name}' completed")


@router.post(
    "/create-from-url",
    status_code=202,
    response_model=KnowledgeBaseUrlCreateResponse | KnowledgeBaseCreationOperationResponse,
    response_model_exclude_none=True,
)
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    """
    Create knowledge base from website URL.

    Crawls website starting from the provided URL and indexes all discovered pages.

    Features:
    - Intelligent crawling with depth limits
    - Pattern-based inclusion/exclusion
    - Respectful delays between requests
    - Automatic HTML structure extraction

    Crawling and indexing always run in a background task; the KB is saved with a
    "queued" processing status and the endpoint returns 202 immediately so the
    caller never blocks on the crawl.
    """
    from framework.knowledge.creation import creation_operations_enabled

    operations_enabled = creation_operations_enabled()
    if operations_enabled:
        await require_tenant_admin_principal(
            current_user, detail="Tenant admin permission required to create a knowledge base."
        )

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
    validate_kb_icon_request(icon)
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

    from framework.knowledge.creation import (
        CreationConflictError,
        CreationLimitError,
        ManifestInput,
        submit_operation,
    )

    if operations_enabled:
        idempotency_key = require_idempotency_key(idempotency_key)
        settings = {
            "name": name,
            "description": description,
            "source_type": "website",
            "tags_list": tags_list,
            "group": group,
            "icon": icon,
            "icon_color": icon_color,
            "animation_type": animation_type,
            "chunk_size": chunk_size,
            "overlap_percentage": overlap_percentage,
            "chunking_strategy": chunking_strategy,
            "vector_db_type": vector_db_type,
            "kb_meta": kb_meta,
            "chunk_context_model": chunk_context_model,
            "enrichment_schema": parsed_enrichment_schema,
            "multi_vector_fields": fields_list,
            "reranker_model": reranker_model,
            "default_title_alpha": default_title_alpha,
            "default_field_alphas_map": default_field_alphas_map,
            "is_public": True,
            "created_by_user_id": current_user.user_id,
            "source_config": {
                "website": {
                    "max_crawl_depth": max_crawl_depth,
                    "max_crawl_pages": max_crawl_pages,
                    "crawl_delay": crawl_delay,
                    "exclude_patterns": exclude_list,
                    "include_patterns": include_list,
                }
            },
        }
        try:
            operation = await submit_operation(
                tenant_id=current_user.tenant_name,
                actor_id=current_user.user_id,
                idempotency_key=idempotency_key,
                name=name,
                source_type="website",
                settings=settings,
                manifests=[
                    ManifestInput(
                        source_type="website",
                        source_definition={
                            "url": website_url,
                            "max_crawl_depth": max_crawl_depth,
                            "max_crawl_pages": max_crawl_pages,
                            "crawl_delay": crawl_delay,
                            "exclude_patterns": exclude_list,
                            "include_patterns": include_list,
                        },
                    )
                ],
                runtime_context={"tenant_id": current_user.tenant_name},
            )
        except CreationConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except CreationLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        response.status_code = status.HTTP_202_ACCEPTED
        response.headers["Location"] = f"/api/v1/knowledge-base-operations/{operation['id']}"
        return operation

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
        created_by_user_id=current_user.user_id,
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

    kb.source_config = {
        **(kb.source_config or {}),
        "website": {
            **((kb.source_config or {}).get("website") or {}),
            "processing_status": "queued",
        },
    }
    await kb.save_to_database()
    background_tasks.add_task(_process_url_kb_in_background, kb, current_user.tenant_name)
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
