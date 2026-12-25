"""Adapt reviewed source definitions to the existing knowledge-base ingestion routes."""

from io import BytesIO
from typing import Literal, Self

from fastapi import Request, UploadFile
from pydantic import Field, model_validator

from agentflow_core.agents.resource_drafts import ResourceDraftCreation
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.attachment_access import get_authorized_attachment_metadata
from agentflow_core.app.endpoints.knowledge_bases.create_from_files import create_kb_from_files
from agentflow_core.app.endpoints.knowledge_bases.create_from_url import create_kb_from_url
from agentflow_core.app.endpoints.knowledge_bases.response_models import KnowledgeBaseCreateJobResponse
from agentflow_core.app.endpoints.knowledge_bases.update import UpdateKnowledgeBaseRequest
from agentflow_core.app.resource_draft_context import request_with_resource_draft
from agentflow_core.attachment_policy import MAX_ATTACHMENT_FILE_SIZE_BYTES
from agentflow_core.attachments import fetch_attachment_bytes
from agentflow_core.config.settings import DEFAULT_CHUNK_CONTEXT_MODEL
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.authoring import KnowledgeBaseCreateDefinition, WebsiteSource


class KnowledgeBaseUpdateDefinition(UpdateKnowledgeBaseRequest):
    index_operation: Literal["refresh", "reindex"] | None = Field(
        default=None,
        description="After saving definition changes, submit refresh for a website or reindex for stored files. "
        "Send this field alone. Returns a durable job receipt; read the KB to verify index readiness.",
    )

    @model_validator(mode="after")
    def _index_operation_is_separate(self) -> Self:
        if "index_operation" in self.model_fields_set:
            if self.index_operation is None:
                raise ValueError("index_operation must be refresh or reindex")
            if self.model_fields_set != {"index_operation"}:
                raise ValueError("Save definition changes before submitting an index operation separately.")
        return self


async def create_knowledge_base_definition(
    document: KnowledgeBaseCreateDefinition,
    request: Request,
    principal: AuthenticatedPrincipal,
    *,
    draft_creation: ResourceDraftCreation | None = None,
) -> KnowledgeBaseCreateJobResponse:
    if draft_creation is not None:
        request = request_with_resource_draft(request, draft_creation)
    # Pass every Form default explicitly: this is an internal call, not FastAPI's HTTP argument binding.
    config = {
        "request": request,
        "current_user": principal,
        "name": document.name,
        "description": document.description,
        "tags": ",".join(document.tags),
        "group": "Knowledge Bases",
        "icon": document.icon,
        "icon_color": None,
        "animation_type": None,
        "chunk_size": None,
        "overlap_percentage": 0.125,
        "chunk_overlap": None,
        "chunking_strategy": "html" if isinstance(document.source, WebsiteSource) else None,
        "embedding_model": None,
        "vector_db_type": "pgvector",
        "enable_llm_enrichment": True,
        "enrichment_schema": None,
        "chunk_context_model": DEFAULT_CHUNK_CONTEXT_MODEL,
        "reranker_model": None,
        "multi_vector_fields": None,
        "kb_metadata": None,
        "default_title_alpha": None,
        "default_field_alphas": None,
    }
    if isinstance(document.source, WebsiteSource):
        return await create_kb_from_url(
            **config,
            website_url=document.source.url,
            max_crawl_depth=document.source.max_crawl_depth,
            max_crawl_pages=document.source.max_crawl_pages,
            crawl_delay=1.0,
            exclude_patterns=None,
            include_patterns=None,
        )
    files: list[UploadFile] = []
    total_bytes = 0
    try:
        # At most ten selected attachments, read sequentially. Authorization precedes each original-byte read.
        for file_id in document.source.file_ids:
            metadata = await get_authorized_attachment_metadata(file_id, principal)
            if metadata["file_size"] + total_bytes > MAX_ATTACHMENT_FILE_SIZE_BYTES:
                raise ApiError(
                    422, ErrorCode.KNOWLEDGE_BASE_SOURCES_TOO_LARGE, "Selected files exceed the 100 MiB draft limit."
                )
            content = await fetch_attachment_bytes(file_id, tenant=principal.tenant_name)
            total_bytes += len(content)
            if total_bytes > MAX_ATTACHMENT_FILE_SIZE_BYTES:
                raise ApiError(
                    422, ErrorCode.KNOWLEDGE_BASE_SOURCES_TOO_LARGE, "Selected files exceed the 100 MiB draft limit."
                )
            files.append(UploadFile(file=BytesIO(content), filename=metadata["original_name"]))
        return await create_kb_from_files(**config, files=files, archive=None, archive_bytes=None)
    finally:
        for upload in files:
            await upload.close()
