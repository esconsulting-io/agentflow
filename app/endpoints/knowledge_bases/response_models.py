"""Response models for knowledge-base endpoints."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class KnowledgeBaseCreateResponse(BaseModel):
    """Response returned after creating a file-backed knowledge base."""

    message: str = Field(..., description="Human-readable creation result")
    id: str = Field(..., description="Knowledge base ID")
    name: str = Field(..., description="Knowledge base name")
    files_uploaded: int = Field(..., description="Number of files uploaded to backing storage")
    status: str = Field(..., description="Creation status")
    configuration: dict[str, Any] = Field(..., description="Persisted knowledge-base configuration")
    source_type: str = Field(..., description="Detected source type")


class KnowledgeBaseUrlCreateResponse(BaseModel):
    """Response returned after creating a website-backed knowledge base."""

    message: str = Field(..., description="Human-readable creation result")
    id: str = Field(..., description="Knowledge base ID")
    name: str = Field(..., description="Knowledge base name")
    website_url: str = Field(..., description="Validated root URL that was crawled")
    pages_crawled: int = Field(..., description="Number of pages indexed during creation")
    status: str = Field(..., description="Creation status")
    configuration: dict[str, Any] = Field(..., description="Persisted knowledge-base configuration")
    source_type: str = Field(..., description="Source type")


class KnowledgeBaseUpdateResponse(BaseModel):
    """Response returned after updating knowledge-base configuration."""

    message: str = Field(..., description="Human-readable update result")
    id: str = Field(..., description="Knowledge base ID")
    name: str = Field(..., description="Knowledge base name")
    description: str | None = Field(None, description="Knowledge base description")
    updated_fields: list[str] = Field(..., description="Fields changed by the request")
    configuration: dict[str, Any] = Field(..., description="Updated knowledge-base configuration")
    requires_refresh: bool | None = Field(None, description="Whether website changes require a refresh")


class KnowledgeBaseDocumentUploadResponse(BaseModel):
    """Response returned after queueing document ingestion."""

    kb_id: str = Field(..., description="Knowledge base ID")
    job_id: str = Field(..., description="Batch job ID to poll for ingestion progress")
    files_queued: int = Field(..., description="Number of files queued for ingestion")
    status: str = Field(..., description="Initial batch job status; poll the batch job for live progress")
