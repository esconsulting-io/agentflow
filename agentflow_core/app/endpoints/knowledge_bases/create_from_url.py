"""
KB Creation from URL Crawling

Focused endpoint for creating knowledge bases from website URLs.
Crawls websites and extracts content for indexing.
"""

from typing import Annotated, Literal
import uuid

from fastapi import Depends, Form, Request
from pydantic import ValidationError

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import RESOURCE_ACCESS, authorize
from agentflow_core.app.endpoints.knowledge_bases import logger, router
from agentflow_core.app.endpoints.knowledge_bases.api_errors import knowledge_base_scope_write_errors
from agentflow_core.app.endpoints.knowledge_bases.authorization import selected_knowledge_base_operation_scope
from agentflow_core.app.endpoints.knowledge_bases.processors import (
    knowledge_base_settings_error,
    parse_field_alphas,
    parse_json_field,
    parse_kb_metadata_field,
    parse_multi_vector_fields,
    parse_url_patterns,
    resolve_kb_embedding_model,
    resolve_overlap_percentage,
    validate_kb_animation_type_request,
    validate_kb_config,
    validate_kb_icon_request,
    validate_website_crawl_config,
)
from agentflow_core.app.endpoints.knowledge_bases.response_models import KnowledgeBaseCreateJobResponse
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.app.resource_draft_context import resource_draft_creation
from agentflow_core.config.settings import DEFAULT_CHUNK_CONTEXT_MODEL
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge_bases.creation_runtime import create_kb_instance, submit_website_creation_job
from agentflow_core.plugins.catalog_scope import catalog_owner_path
from agentflow_core.security.url_safety import UnsafeUrlError, assert_url_fetch_allowed


@router.post(
    "/from-url",
    status_code=202,
    response_model=KnowledgeBaseCreateJobResponse,
    responses=api_error_responses(400, 422, 503),
    openapi_extra={"x-agentflow-heavy-route": True},
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def create_kb_from_url(
    request: Request,
    # Basic configuration
    name: str = Form(...),
    description: str = Form(""),
    website_url: str = Form(...),
    tags: str = Form(""),
    group: str = Form("Knowledge Bases"),
    visibility: Annotated[
        Literal["private", "public"],
        Form(description="Private limits reads to the creator and tenant admins. Public allows readers in scope."),
    ] = "private",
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
):
    """
    Create knowledge base from website URL.

    Crawls website starting from the provided URL and indexes all discovered pages.

    Features:
    - Intelligent crawling with depth limits
    - Pattern-based inclusion/exclusion
    - Respectful delays between requests
    - Automatic HTML structure extraction

    The knowledge base is saved inactive and one crawl job is queued; it
    becomes active only when that job succeeds. Poll ``GET /batches/{job_id}``.
    It is not assigned to any agent.
    """
    draft_creation = resource_draft_creation(request)
    selected_scope_path, current_user = await selected_knowledge_base_operation_scope(request, current_user)
    creation_scope = selected_scope_path[-1] if selected_scope_path else None
    owner_path = catalog_owner_path(selected_scope_path or ())
    owner_scope = owner_path[-1] if owner_path else None
    budget_context = current_user.runtime_budget_context
    if budget_context is None:
        raise ApiError(
            503,
            ErrorCode.KNOWLEDGE_BASE_CREATION_BUDGET_UNAVAILABLE,
            "Budget context is unavailable for knowledge-base creation.",
        )

    # Validate URL format
    if not website_url or not website_url.strip():
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_URL_REQUIRED, "website_url is required")

    try:
        website_url = await assert_url_fetch_allowed(website_url)
    except UnsafeUrlError as e:
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_URL_INVALID, str(e)) from e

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
        owner_scope=owner_scope,
        check_name_uniqueness=draft_creation is None,
    )
    resolved_embedding_model = await resolve_kb_embedding_model(embedding_model, current_user.tenant_name)

    try:
        kb = create_kb_instance(
            name=name,
            description=description,
            tenant=current_user.tenant_name,
            embedding_model=resolved_embedding_model,
            source_paths=[website_url],
            source_type="website",
            tags_list=tags_list,
            group=group,
            icon=icon,
            icon_color=icon_color,
            animation_type=animation_type,
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            chunking_strategy=chunking_strategy,
            kb_meta=kb_meta,
            chunk_context_model=chunk_context_model,
            enrichment_schema=parsed_enrichment_schema,
            multi_vector_fields=fields_list,
            reranker_model=reranker_model,
            default_title_alpha=default_title_alpha,
            default_field_alphas_map=default_field_alphas_map,
            is_public=visibility == "public",
            created_by_user_id=current_user.user_id,
            owner_scope=owner_scope,
            kb_id=str(uuid.uuid4()),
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
    except ValidationError as exc:
        raise knowledge_base_settings_error(exc) from exc

    with knowledge_base_scope_write_errors():
        job_id = await submit_website_creation_job(
            kb=kb,
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_name,
            budget_context=budget_context,
            creation_scope=creation_scope,
            draft_creation=draft_creation,
        )
    logger.info(f"Queued KB '{name}' website crawl as job {job_id}: {website_url}")
    return KnowledgeBaseCreateJobResponse(knowledge_base_id=kb.id, job_id=job_id)
