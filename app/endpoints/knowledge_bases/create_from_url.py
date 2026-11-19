"""
KB Creation from URL Crawling

Focused endpoint for creating knowledge bases from website URLs.
Crawls websites and extracts content for indexing.
"""

import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

from fastapi import BackgroundTasks, Depends, Form, Header, HTTPException, Request, Response, status

from app.api_errors import api_error_responses
from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.api_errors import knowledge_base_scope_write_error, knowledge_base_scope_write_errors
from app.endpoints.knowledge_bases.helpers import knowledge_base_binding_target, selected_knowledge_base_operation_scope
from app.endpoints.knowledge_bases.idempotency import require_idempotency_key
from app.endpoints.knowledge_bases.processors import (
    parse_field_alphas,
    parse_json_field,
    parse_kb_metadata_field,
    parse_multi_vector_fields,
    parse_url_patterns,
    resolve_overlap_percentage,
    validate_kb_animation_type_request,
    validate_kb_config,
    validate_kb_embedding_model,
    validate_kb_icon_request,
    validate_website_crawl_config,
)
from app.endpoints.knowledge_bases.response_models import (
    KnowledgeBaseCreationOperationResponse,
    KnowledgeBaseUrlCreateResponse,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import DEFAULT_CHUNK_CONTEXT_MODEL
from framework.knowledge.creation_runtime import create_kb_instance, rebuild_provisional_kb, register_kb_in_registry
from framework.knowledge.kb_lifecycle import delete_kb_resources_by_identity
from framework.knowledge.kb_persistence import (
    WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL,
    publish_provisional_website_ingestion,
    save_website_processing_status_best_effort,
    start_provisional_website_ingestion,
    touch_website_processing_heartbeat,
)
from framework.knowledge.scope_policy import KnowledgeBaseOwnerError
from framework.knowledge.sources.url_safety import UnsafeUrlError, assert_url_fetch_allowed
from framework.plugins.contracts import PluginProviderUnavailableError

_WEBSITE_PROCESSING_HEARTBEAT_SECONDS = 10.0
_T = TypeVar("_T")


class _WebsiteIngestionLeaseLostError(RuntimeError):
    """The reaper or another owner fenced this request-owned ingestion."""


async def _require_website_processing_lease(kb_id: str) -> None:
    try:
        renewed = await touch_website_processing_heartbeat(kb_id)
    except Exception as exc:  # noqa: BLE001 - unknown lease state must fail closed to the reaper.
        raise _WebsiteIngestionLeaseLostError("website ingestion processing lease could not be verified") from exc
    if not renewed:
        raise _WebsiteIngestionLeaseLostError("website ingestion processing lease was lost")


async def _acquire_website_processing_lease(kb: Any) -> None:
    try:
        started = await start_provisional_website_ingestion(str(kb.id))
    except Exception as exc:  # noqa: BLE001 - unknown lease state belongs to durable recovery.
        raise _WebsiteIngestionLeaseLostError("website ingestion processing lease could not be acquired") from exc
    if not started:
        raise _WebsiteIngestionLeaseLostError("website ingestion processing lease was already claimed")

    source_config = dict(kb.source_config or {})
    website_config = dict(source_config.get("website") or {})
    source_config["processing_status"] = "processing"
    source_config["website"] = website_config
    kb.source_config = source_config


async def _run_with_website_processing_heartbeat(
    awaitable: Coroutine[Any, Any, _T],
    kb_id: str,
) -> _T:
    """Cancel request-owned ingestion if its durable processing lease is lost."""

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(_WEBSITE_PROCESSING_HEARTBEAT_SECONDS)
            await _require_website_processing_lease(kb_id)

    work_task = asyncio.create_task(awaitable)
    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        done, _pending = await asyncio.wait({work_task, heartbeat_task}, return_when=asyncio.FIRST_COMPLETED)
        if heartbeat_task in done:
            await heartbeat_task
        result = await work_task
        await _require_website_processing_lease(kb_id)
        return result
    finally:
        for task in (work_task, heartbeat_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(work_task, heartbeat_task, return_exceptions=True)


async def _process_url_kb_in_background(kb, tenant_name: str) -> None:  # noqa: ANN001
    from framework.database.connection import tenant_context

    def _mark_failed_creation_stale() -> None:
        source_config = dict(kb.source_config or {})
        website_config = dict(source_config.get("website") or {})
        website_config["needs_refresh"] = True
        source_config["website"] = website_config
        kb.source_config = source_config

    async def _remove_failed_provisional_kb(error: Exception) -> None:
        try:
            await delete_kb_resources_by_identity(
                kb_id=kb.id,
                kb_name=kb.name,
                include_legacy_uploads=False,
            )
        except Exception as cleanup_error:  # noqa: BLE001 — keep the failed row hidden if cleanup breaks
            logger.error(
                "Could not clean up failed background URL knowledge base",
                event="knowledge_base_url_cleanup_failed",
                data={"kb_id": str(kb.id), "error_type": type(cleanup_error).__name__},
            )
            _mark_failed_creation_stale()
            await save_website_processing_status_best_effort(kb, "cleanup_pending", str(error), is_active=False)

    async with tenant_context(tenant_name):
        try:
            await _acquire_website_processing_lease(kb)
            await _run_with_website_processing_heartbeat(rebuild_provisional_kb(kb), str(kb.id))
        except _WebsiteIngestionLeaseLostError:
            logger.warning(
                "Background URL knowledge-base creation lost its processing lease",
                event="knowledge_base_url_creation_lease_lost",
                data={"kb_id": str(kb.id)},
            )
            return
        except UnsafeUrlError as e:
            logger.warning(
                "Background URL knowledge-base creation rejected",
                event="knowledge_base_url_creation_rejected",
                data={"kb_id": str(kb.id), "error_type": type(e).__name__},
            )
            await _remove_failed_provisional_kb(e)
        except Exception as e:  # noqa: BLE001 — background task must persist failure state
            logger.error(
                "Background URL knowledge-base creation failed",
                event="knowledge_base_url_creation_failed",
                data={"kb_id": str(kb.id), "error_type": type(e).__name__},
            )
            await _remove_failed_provisional_kb(e)
        else:
            try:
                published = await publish_provisional_website_ingestion(
                    str(kb.id),
                    expected_status="processing",
                    required_protocol=WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL,
                )
            except Exception as exc:  # noqa: BLE001 - atomic publication remains recoverable by the reaper.
                logger.error(
                    "Background URL knowledge-base publication was deferred",
                    event="knowledge_base_url_publication_deferred",
                    data={"kb_id": str(kb.id), "error_type": type(exc).__name__},
                )
                return
            if not published:
                logger.warning(
                    "Background URL knowledge-base publication ownership changed",
                    event="knowledge_base_url_publication_fenced",
                    data={"kb_id": str(kb.id)},
                )
                return

            source_config = dict(kb.source_config or {})
            website_config = dict(source_config.get("website") or {})
            source_config["processing_status"] = "ready"
            website_config.pop("processing_error", None)
            source_config["website"] = website_config
            kb.source_config = source_config
            try:
                await register_kb_in_registry(kb)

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
    "/from-url",
    status_code=202,
    response_model=KnowledgeBaseUrlCreateResponse | KnowledgeBaseCreationOperationResponse,
    response_model_exclude_none=True,
    responses=api_error_responses(400, 503),
)
async def create_kb_from_url(
    request: Request,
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
    # Chunking configuration. ``chunk_size`` omitted/null = auto: the source
    # document type's YAML default size applies; an int overrides uniformly.
    chunk_size: int | None = Form(None),
    overlap_percentage: float = Form(0.125),
    chunk_overlap: int | None = Form(None),
    chunking_strategy: str | None = Form("html"),
    embedding_model: str | None = Form(None),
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

    Crawling and indexing always run in a background task. A provisional,
    inactive resource is saved with a "queued" processing status and the
    endpoint returns 202 immediately; it becomes an active knowledge base only
    after indexing succeeds.
    """
    from framework.knowledge.creation import creation_operations_enabled

    operations_enabled = creation_operations_enabled()
    selected_scope_path, current_user = await selected_knowledge_base_operation_scope(request, current_user)
    if selected_scope_path is not None and not operations_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scoped knowledge-base creation requires durable creation operations.",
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
    validate_kb_animation_type_request(animation_type)
    tags_list = [tag.strip() for tag in tags.split(",") if tag.strip()] if tags else []
    kb_meta = parse_kb_metadata_field(kb_metadata)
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
        owner_scope=selected_scope_path[-1] if selected_scope_path is not None else None,
    )
    await validate_kb_embedding_model(embedding_model, current_user.tenant_name)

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
            "embedding_model": embedding_model,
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
                runtime_context={
                    "tenant_id": current_user.tenant_name,
                    "knowledge_base_binding": knowledge_base_binding_target(selected_scope_path),
                    "budget_context": (
                        current_user.runtime_budget_context.model_dump(mode="json", by_alias=True, exclude_none=True)
                        if current_user.runtime_budget_context is not None
                        else None
                    ),
                },
            )
        except CreationConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except CreationLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except (PluginProviderUnavailableError, KnowledgeBaseOwnerError) as exc:
            raise knowledge_base_scope_write_error(exc) from exc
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
        embedding_model=embedding_model,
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
        owner_scope=selected_scope_path[-1] if selected_scope_path is not None else None,
        # Source-specific knobs live under source_config[<source_type>].
        source_config={
            "website": {
                "max_crawl_depth": max_crawl_depth,
                "max_crawl_pages": max_crawl_pages,
                "crawl_delay": crawl_delay,
                "exclude_patterns": exclude_list,
                "include_patterns": include_list,
                "provisional_publication_protocol": WEBSITE_PROVISIONAL_PUBLICATION_PROTOCOL,
            }
        },
    )

    kb.source_config = {
        **(kb.source_config or {}),
        "processing_status": "queued",
    }
    # This is a provisional ingestion resource, not yet a knowledge base.
    # Active catalog/search visibility begins only after indexing succeeds.
    with knowledge_base_scope_write_errors():
        await kb.save_to_database(is_active=False)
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
