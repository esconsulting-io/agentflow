"""
KB Creation from URL Crawling

Focused endpoint for creating knowledge bases from website URLs.
Crawls websites and extracts content for indexing.
"""

import json
import re
from typing import Any

from fastapi import Form, HTTPException

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.processors import (
    create_kb_instance,
    parse_field_alphas,
    parse_json_field,
    parse_multi_vector_fields,
    register_kb_in_registry,
    save_kb_manifest,
    validate_kb_config,
)
from config.settings import DEFAULT_CHUNK_CONTEXT_MODEL
from framework.knowledge.knowledge_base import KnowledgeBase


@router.post("/create-from-url", status_code=201)
async def create_kb_from_url(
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
    chunk_size: int = Form(1200),
    overlap_percentage: float = Form(0.125),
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
    enrichment_schema: str | None = Form(None),
    chunk_context_model: str | None = Form(DEFAULT_CHUNK_CONTEXT_MODEL),
    reranker_model: str | None = Form(None),
    multi_vector_fields: str | None = Form(None),
    kb_metadata: str | None = Form(None),
    # Multi-vector weights
    default_title_alpha: float | None = Form(None),
    default_field_alphas: str | None = Form(None),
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
        
        if not re.match(r"^https?://", website_url):
            raise HTTPException(
                status_code=400,
                detail="Website URL must start with http:// or https://"
            )
        
        # Validate configuration
        await validate_kb_config(
            name=name,
            description=description,
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            vector_db_type=vector_db_type,
        )
        
        # Parse tags
        tags_list = [tag.strip() for tag in tags.split(",") if tag.strip()] if tags else []
        
        # Parse include/exclude patterns
        exclude_list = None
        include_list = None
        
        if exclude_patterns:
            try:
                exclude_list = json.loads(exclude_patterns)
                if not isinstance(exclude_list, list):
                    raise ValueError("exclude_patterns must be a JSON array")
            except Exception as e:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid exclude_patterns JSON: {e}"
                ) from e
        
        if include_patterns:
            try:
                include_list = json.loads(include_patterns)
                if not isinstance(include_list, list):
                    raise ValueError("include_patterns must be a JSON array")
            except Exception as e:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid include_patterns JSON: {e}"
                ) from e
        
        # Parse JSON fields
        kb_meta = parse_json_field(kb_metadata, "kb_metadata")
        parsed_enrichment_schema = parse_json_field(enrichment_schema, "enrichment_schema")
        fields_list = parse_multi_vector_fields(multi_vector_fields)
        default_field_alphas_map = parse_field_alphas(default_field_alphas)
        
        # Get tenant for KB creation (uses default tenant for now)
        from framework.database.connection import get_database
        import sqlalchemy as sa
        
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text("SELECT id FROM tenants WHERE name = 'default' LIMIT 1")
            )
            row = result.fetchone()
            if not row:
                raise HTTPException(
                    status_code=500,
                    detail="Default tenant not found. Run migrations to create default tenant."
                )
            kb_tenant_id = str(row[0])
        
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
            # Multi-tenancy (uses default tenant until full auth is implemented)
            tenant_id=kb_tenant_id,
            is_public=True,  # Default tenant KBs are public
            created_by_user_id=None,
            # Website-specific parameters
            max_crawl_depth=max_crawl_depth,
            max_crawl_pages=max_crawl_pages,
            crawl_delay=crawl_delay,
            exclude_patterns=exclude_list,
            include_patterns=include_list,
        )
        
        # For websites, we process synchronously since crawling is typically fast
        # Save to database and initialize
        await kb.save_to_database()
        await kb.initialize()
        
        # Register in runtime registry
        await register_kb_in_registry(kb)
        
        # Save manifest for backward compatibility
        save_kb_manifest(kb, saved_files=None)
        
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
        raise HTTPException(
            status_code=500,
            detail=f"Error creating knowledge base from URL: {str(e)}"
        )

