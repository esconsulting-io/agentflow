"""Response models for knowledge-base endpoints."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictFloat, StrictInt, StrictStr

from app.endpoints.resource_models import CatalogResourceBase
from framework.knowledge.scope_policy import KnowledgeBaseScopeRelation
from framework.plugins.contracts import ScopeRef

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
    truncated: bool | None = Field(
        default=None,
        description=(
            "Whether the evidence budget cut qualified results. Emitted by multi-KB fusion; "
            "single-KB surfaces legitimately omit it (None)."
        ),
    )


class KnowledgeBaseChunkFields(BaseModel):
    """Chunk fields shared by search results and direct chunk lookups."""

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
    document_id: str | None = None
    citation_id: str | None = None
    source: str | None = None
    viewer_locator: KnowledgeBaseDocumentViewerLocator | None = None


class KnowledgeBaseSearchDocumentResponse(KnowledgeBaseChunkFields):
    """Stable chunk shape used by single- and multi-KB search responses; single-KB surfaces omit ``kb_id``."""

    kb_id: str | None = None


class KnowledgeBaseSearchResponse(BaseModel):
    """Response contract for a KB search result set."""

    model_config = ConfigDict(extra="forbid")

    documents: list[KnowledgeBaseSearchDocumentResponse]
    total_results: int
    search_metadata: KnowledgeBaseSearchMetadataResponse


class KnowledgeBaseChunkFoundResponse(KnowledgeBaseChunkFields):
    """One stored chunk, in the search-result chunk shape."""

    status: Literal["found"]
    chunk_id: str
    kb_id: str
    kb_name: str


class KnowledgeBaseChunkMissingResponse(BaseModel):
    """A chunk lookup that found no chunk (``not_found``) or could not read the index (``error``)."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["not_found", "error"]
    chunk_id: str
    kb_id: str
    kb_name: str
    message: str


KnowledgeBaseChunkResponse = Annotated[
    KnowledgeBaseChunkFoundResponse | KnowledgeBaseChunkMissingResponse,
    Field(discriminator="status"),
]


class KnowledgeBaseContentFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_file: str | None


class KnowledgeBaseContentPage(BaseModel):
    """One page of a knowledge base's stored chunks."""

    model_config = ConfigDict(extra="forbid")

    chunks: list[KnowledgeBaseSearchDocumentResponse]
    total_chunks: int
    page: int
    page_size: int
    total_pages: int
    has_next: bool
    has_previous: bool
    filter: KnowledgeBaseContentFilter


class KnowledgeBaseFilesUpdateResponse(BaseModel):
    """Result of appending, replacing, or removing a knowledge base's source files."""

    model_config = ConfigDict(extra="forbid")

    message: str
    action: Literal["append", "replace", "remove"]
    files: int = Field(..., description="Source files in the knowledge base after the update")
    chunks: int = Field(..., description="Indexed chunks in the knowledge base after the update")
    status: Literal["completed"]


class KnowledgeBaseDocumentRefreshResponse(BaseModel):
    """Result of reprocessing one stored document."""

    model_config = ConfigDict(extra="forbid")

    message: str
    kb_name: str
    document_id: str
    status: Literal["added", "updated", "skipped", "skipped_empty"]
    chunk_count: int
    file_hash: str | None


class KnowledgeBaseTemplateSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str | None = None
    url: str | None = None
    url_from: str | None = None
    crawl: dict[str, JsonValue] | None = None


class KnowledgeBaseTemplateResponse(BaseModel):
    """A code-managed knowledge-base recipe (``knowledge_bases/<name>/KB.yaml``)."""

    model_config = ConfigDict(extra="forbid")

    key: str
    name: str
    description: str
    agents: list[str]
    source_type: str
    source: KnowledgeBaseTemplateSource
    defaults: dict[str, JsonValue]
    template_only: bool


class KnowledgeBaseCapabilityFeatures(BaseModel):
    model_config = ConfigDict(extra="forbid")

    creation_operations: bool


class KnowledgeBaseCapabilitiesResponse(BaseModel):
    """Knowledge-base features this deployment supports."""

    model_config = ConfigDict(extra="forbid")

    features: KnowledgeBaseCapabilityFeatures


class KnowledgeBaseRefreshStatus(str, Enum):
    """Durable lifecycle states exposed by the knowledge-base refresh job."""

    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class KnowledgeBaseRefreshProgress(BaseModel):
    """Durable progress projection for one refresh job."""

    model_config = ConfigDict(extra="forbid")

    processed: StrictInt = Field(..., ge=0)
    total: StrictInt = Field(..., ge=0)
    percent: StrictFloat = Field(..., ge=0.0, le=100.0)


class KnowledgeBaseRefreshResult(BaseModel):
    """Terminal result of a successful refresh or reindex."""

    model_config = ConfigDict(extra="forbid")

    documents_indexed: StrictInt = Field(..., ge=0)
    chunks_indexed: StrictInt = Field(..., ge=0)


class KnowledgeBaseRefreshError(BaseModel):
    """Safe, bounded terminal refresh or reindex failure."""

    model_config = ConfigDict(extra="forbid")

    code: Literal["refresh_failed", "refresh_cancelled", "reindex_failed", "reindex_cancelled"]
    message: StrictStr = Field(..., max_length=1000)


class KnowledgeBaseRefreshApiError(BaseModel):
    """Structured HTTP error returned by refresh submission/status routes."""

    model_config = ConfigDict(extra="forbid")

    code: StrictStr = Field(..., max_length=100)
    message: StrictStr = Field(..., max_length=1000)


class _KnowledgeBaseRefreshResponseBase(BaseModel):
    """Fields shared by every durable refresh response branch."""

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    kb_id: UUID
    progress: KnowledgeBaseRefreshProgress
    created_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None


class KnowledgeBaseRefreshPendingResponse(_KnowledgeBaseRefreshResponseBase):
    """Queued or actively processing refresh; no terminal payload is allowed."""

    status: Literal[KnowledgeBaseRefreshStatus.QUEUED, KnowledgeBaseRefreshStatus.PROCESSING]
    result: None = None
    error: None = None


class KnowledgeBaseRefreshCompletedResponse(_KnowledgeBaseRefreshResponseBase):
    """Successfully published refresh with its required durable result."""

    status: Literal[KnowledgeBaseRefreshStatus.COMPLETED]
    result: KnowledgeBaseRefreshResult
    error: None = None


class KnowledgeBaseRefreshFailedResponse(_KnowledgeBaseRefreshResponseBase):
    """Terminal failed or cancelled refresh with its required error payload."""

    status: Literal[KnowledgeBaseRefreshStatus.FAILED, KnowledgeBaseRefreshStatus.CANCELLED]
    result: None = None
    error: KnowledgeBaseRefreshError


KnowledgeBaseRefreshJobResponse = Annotated[
    KnowledgeBaseRefreshPendingResponse | KnowledgeBaseRefreshCompletedResponse | KnowledgeBaseRefreshFailedResponse,
    Field(discriminator="status"),
]


class KnowledgeBaseCreateResponse(BaseModel):
    """Response returned after creating a file-backed knowledge base."""

    message: str = Field(..., description="Human-readable creation result")
    id: str = Field(..., description="Knowledge base ID")
    name: str = Field(..., description="Knowledge base name")
    status: str = Field(..., description="Creation status")
    configuration: dict[str, Any] = Field(..., description="Persisted knowledge-base configuration")
    source_type: str = Field(..., description="Detected source type")


class KnowledgeBaseCreationAttemptResponse(BaseModel):
    id: str
    number: int
    stage: str
    progress_percent: int = Field(ge=0, le=100)


class KnowledgeBaseCreationSafeErrorResponse(BaseModel):
    category: str
    message: str
    diagnostic_ref: str | None = None


class KnowledgeBaseCreationOperationResponse(BaseModel):
    id: str
    name: str
    source_type: str
    owner_protocol_version: int | None = Field(default=None, ge=1)
    owner_intent: Literal["product_global", "selected_scope"] | None = None
    owner_scope: ScopeRef | None = None
    knowledge_base_id: str | None = None
    status: str
    terminal_intent: str | None = None
    attempt: KnowledgeBaseCreationAttemptResponse
    allowed_actions: list[str]
    safe_error: KnowledgeBaseCreationSafeErrorResponse | None = None
    retention_expires_at: datetime | None = None
    version: int
    created_at: datetime
    updated_at: datetime


class KnowledgeBaseCreationOperationListResponse(BaseModel):
    items: list[KnowledgeBaseCreationOperationResponse]
    next_cursor: datetime | None = None


class KnowledgeBaseCreationActionRequest(BaseModel):
    expected_version: int = Field(ge=1)


class KnowledgeBaseUrlCreateResponse(BaseModel):
    """Response returned after creating a knowledge base from a website source."""

    message: str = Field(..., description="Human-readable creation result")
    id: str = Field(..., description="Knowledge base ID")
    name: str = Field(..., description="Knowledge base name")
    website_url: str = Field(..., description="Validated root URL that was crawled")
    pages_crawled: int = Field(..., description="Number of pages indexed during creation")
    status: str = Field(..., description="Creation status")
    configuration: dict[str, Any] = Field(..., description="Persisted knowledge-base configuration")
    source_type: str = Field(..., description="Source type")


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


class KnowledgeBaseSearchFeatures(BaseModel):
    reranking: bool
    query_expansion: bool
    hyde: bool
    surrounding_chunks: bool
    llm_metadata_enrichment: bool
    contextual_retrieval: bool
    multi_vector: bool


class KnowledgeBaseSearchCapabilities(BaseModel):
    search_types: list[Literal["semantic", "keyword", "hybrid"]]
    features: KnowledgeBaseSearchFeatures


class KnowledgeBaseSummary(CatalogResourceBase):
    """A knowledge base in the catalog (``GET /knowledge-bases``, ``GET /agents/{agent_id}/knowledge-bases``).

    ``source`` is ``system`` exactly for rows synced by ``system_kb()`` (``extra_metadata.managed_by``), ``editable``
    is whether the caller may change or delete it (owner or tenant admin, within the selected owner scope).
    """

    description: str | None = None  # pyright: ignore[reportIncompatibleVariableOverride]
    tags: list[str]
    group: str | None
    icon: str | None
    icon_variant: str | None
    icon_color: str | None
    animation_type: str | None
    source_type: str | None
    source_paths: list[str] | None
    vector_db_type: str | None
    chunk_size: int | None
    overlap_percentage: float | None
    chunking_strategy: str | None
    embedding_model: str | None
    enrichment_schema: JsonValue
    contextual_model: str | None
    contextual_mode: str | None
    contextual_batch_size: int | None
    context_max_chars: int | None
    multi_vector_fields: JsonValue
    default_title_alpha: float | None
    default_field_alphas: JsonValue
    reranker_model: str | None
    reranker_top_n: int | None
    query_processor_config: JsonValue
    source_config: JsonValue
    processing_status: str | None
    processing_error: str | None
    requires_refresh: bool
    refresh_required_settings: list[str]
    requires_reindex: bool
    searchable_index_fingerprint: str | None
    searchable_index_version: JsonValue
    file_count: int
    document_count: int
    chunk_count: int
    index_state: Literal["empty", "ready"]
    enrichment_completed_at: datetime | None
    is_public: bool
    created_by_user_id: str | None
    owner_scope: ScopeRef | None
    scope_relation: KnowledgeBaseScopeRelation
    capabilities: KnowledgeBaseSearchCapabilities


class KnowledgeBaseProcessingStats(BaseModel):
    total_characters: int
    total_words: int
    avg_chunk_size: float


class KnowledgeBaseDetail(KnowledgeBaseSummary):
    """One knowledge base (``GET`` / ``PATCH /knowledge-bases/{knowledge_base_id}``)."""

    processing_stats: KnowledgeBaseProcessingStats


class KnowledgeBasePreviewChunkQuality(BaseModel):
    token_count: int
    character_count: int
    word_count: int


class KnowledgeBasePreviewChunk(BaseModel):
    id: str | None
    chunk_index: int | None
    content_preview: str
    metadata: dict[str, Any]
    quality: KnowledgeBasePreviewChunkQuality


class KnowledgeBasePreviewFileMetrics(BaseModel):
    sampled_chunks: int
    approx_word_count: int
    approx_token_count: int
    approx_character_count: int
    estimated_total_chunks: int | None


class KnowledgeBasePreviewFile(BaseModel):
    """One sampled file (or crawled page, keyed by URL) and its first chunks."""

    filename: str
    original_name: str
    source_type: str | None
    error: str | None = None
    chunks: list[KnowledgeBasePreviewChunk]
    metrics: KnowledgeBasePreviewFileMetrics


class KnowledgeBasePreviewChunking(BaseModel):
    chunk_size: int | None
    chunk_overlap: int | None
    chunking_strategy: str | None


class KnowledgeBasePreviewMetrics(BaseModel):
    total_files_sampled: int
    total_sampled_chunks: int


class KnowledgeBasePreviewSuggestions(BaseModel):
    kb_metadata_keys: list[str]
    multi_vector_fields: list[str]
    llm_enrichment_recommended: bool
    kb_description: str | None = None
    metadata_suggestions: list[JsonValue] = Field(default_factory=list)


class KnowledgeBaseFilePreview(BaseModel):
    files: list[KnowledgeBasePreviewFile]
    chunking: KnowledgeBasePreviewChunking
    metrics: KnowledgeBasePreviewMetrics
    supported_strategies: list[dict[str, Any]]
    warnings: list[str]


class KnowledgeBaseFlatPreview(BaseModel):
    """``flatten=true``: one table row per sampled chunk."""

    rows: list[dict[str, Any]]
    columns: list[str]
    chunking: KnowledgeBasePreviewChunking
    metrics: KnowledgeBasePreviewMetrics
    supported_strategies: list[dict[str, Any]]
    warnings: list[str]


class KnowledgeBasePreviewResponse(BaseModel):
    """``POST /knowledge-bases/preview`` without ``stream`` (streaming responses are SSE)."""

    preview: KnowledgeBaseFilePreview | KnowledgeBaseFlatPreview
    suggestions: KnowledgeBasePreviewSuggestions


class KnowledgeBaseCrawlError(BaseModel):
    url: str
    status: int | str
    error: str


class KnowledgeBaseWebsitePreview(KnowledgeBaseFilePreview):
    crawl_errors: list[KnowledgeBaseCrawlError]


class KnowledgeBaseWebsitePreviewResponse(BaseModel):
    """``POST /knowledge-bases/website-preview``."""

    preview: KnowledgeBaseWebsitePreview
    suggestions: KnowledgeBasePreviewSuggestions
