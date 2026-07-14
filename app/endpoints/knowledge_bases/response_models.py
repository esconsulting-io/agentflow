"""Response models for knowledge-base endpoints."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SearchScoreKind = Literal["cosine_similarity", "bm25", "rrf"]
ThresholdAppliedTo = Literal["all_results", "semantic_branch", "none"]


class KnowledgeBaseSearchErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kb_id: str
    kb_name: str
    error: str
    message: str


class KnowledgeBaseSearchTimingResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kb_name: str
    duration_ms: float
    result_count: int


class KnowledgeBaseSearchMetadataResponse(BaseModel):
    """Explicit score and threshold semantics shared by KB search endpoints."""

    model_config = ConfigDict(extra="forbid")

    query: str
    search_type: Literal["semantic", "keyword", "hybrid"]
    limit: int
    similarity_threshold: float | None
    score_kind: SearchScoreKind
    threshold_applied_to: ThresholdAppliedTo
    explanation: str
    processing_time_ms: float | None = None
    knowledge_bases_searched: list[str] = Field(default_factory=list)
    per_kb_limit: int | None = None
    fusion_method: Literal["reciprocal_rank_fusion"] | None = None
    advanced_features: dict[str, Any] | None = None
    errors: list[KnowledgeBaseSearchErrorResponse] | None = None
    kb_timings: list[KnowledgeBaseSearchTimingResponse] | None = None


class KnowledgeBaseSearchDocumentResponse(BaseModel):
    """Stable chunk shape used by single- and multi-KB search responses."""

    model_config = ConfigDict(extra="forbid")

    id: str
    content: str
    metadata: dict[str, Any]
    score: float | None = None
    score_kind: SearchScoreKind | None = None
    semantic_score: float | None = None
    bm25_score: float | None = None
    rrf_score: float | None = None
    source_file: str
    chunk_index: int
    char_count: int
    word_count: int
    kb_id: str | None = None
    document_id: str | None = None
    citation_id: str | None = None
    source: str | None = None
    viewer_locator: KnowledgeBaseDocumentViewerLocator | None = None


class KnowledgeBaseSearchResponse(BaseModel):
    """Response contract for a KB search result set."""

    model_config = ConfigDict(extra="forbid")

    documents: list[KnowledgeBaseSearchDocumentResponse]
    total_results: int
    search_metadata: KnowledgeBaseSearchMetadataResponse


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


class KnowledgeBaseDocumentViewerLocator(BaseModel):
    """Canonical locator shared by KB document metadata and viewer requests."""

    source: Literal["knowledge_base"] = "knowledge_base"
    kb_id: str = Field(..., description="Authorized knowledge-base ID")
    document_id: str = Field(..., description="Exact indexed document ID")


class KnowledgeBaseDocumentResponse(BaseModel):
    """Stable metadata shape for one indexed knowledge-base document."""

    filename: str
    display_name: str
    filepath: str
    document_id: str
    viewer_locator: KnowledgeBaseDocumentViewerLocator | None = None
    s3_key: str | None = None
    file_hash: str | None = None
    chunk_count: int = 0
    size_bytes: int | None = None
    size_mb: float | None = None
    file_type: str | None = None
    media_type: str | None = None
    source_type: str | None = None
    created_at: str | None = None
    last_modified: str | None = None
    processing_status: str = "processed"
    s3_status: str | None = None
