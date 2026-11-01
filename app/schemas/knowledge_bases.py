"""
Pydantic models for Knowledge Base endpoints.

These are kept in a small, router-free module so they can be reused across:
- /api/knowledge-bases/*
- /agent/*/kb/*
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from framework.knowledge.metadata_filters import validate_metadata_filters
from framework.knowledge.search_config import MAX_NEIGHBORING_CHUNKS, get_global_default, get_global_mmr_lambda
from framework.knowledge.search_models import SearchParams
from framework.models.kb_retrieval_options import KBRetrievalOptions


def _normalize_retrieval_weights(model: Any) -> None:
    """Apply the shared retrieval-tuning normalizations in place.

    `KBSearchRequest` and `RetrievalOptions` accept the same set of
    retrieval-tuning fields (`filters_sql`, `neighboring_chunks_count`,
    `alpha`, `vector_weight`, `keyword_weight`). This helper centralizes
    the rejection, promotion, mirroring, and complement logic so the two
    Pydantic models cannot drift.
    """
    if model.filters_sql:
        if model.filters_sql.strip():
            raise ValueError("filters_sql is no longer supported; use metadata_filters instead")
        model.filters_sql = None

    # Treat a non-zero neighboring_chunks_count as enabling surrounding chunks.
    if model.neighboring_chunks_count and model.neighboring_chunks_count > 0:
        model.enable_surrounding_chunks = True

    # alpha and vector_weight are aliases for the vector contribution.
    # keyword_weight is the complementary contribution.
    if model.alpha is not None and model.vector_weight is not None:
        if abs(float(model.alpha) - float(model.vector_weight)) > 1e-9:
            raise ValueError("alpha and vector_weight must match when both are provided")
    elif model.alpha is not None:
        model.vector_weight = float(model.alpha)
    elif model.vector_weight is not None:
        model.alpha = float(model.vector_weight)

    if model.keyword_weight is not None:
        implied_vector_weight = 1.0 - float(model.keyword_weight)
        if model.alpha is not None:
            if abs(float(model.alpha) + float(model.keyword_weight) - 1.0) > 1e-9:
                raise ValueError("vector_weight and keyword_weight must sum to 1.0")
        else:
            model.alpha = implied_vector_weight
            model.vector_weight = implied_vector_weight
    elif model.alpha is not None:
        model.keyword_weight = 1.0 - float(model.alpha)


class KBSearchRequest(BaseModel):
    """Request model for knowledge base search (strict validation).

    ``extra="forbid"`` so removed fields (e.g. ``reranker_model``) raise
    ValidationError rather than being silently accepted — lets clients
    discover that a per-request reranker model override is no longer
    available (pinned at KB creation).
    """

    model_config = ConfigDict(extra="forbid")

    query: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="Search query string",
    )

    search_type: Literal["semantic", "keyword", "hybrid"] = Field(  # type: ignore[assignment]
        default_factory=lambda: str(get_global_default("search_type", "hybrid")),
        description="Search type",
    )

    limit: int = Field(
        default_factory=lambda: int(get_global_default("top_k", 10)),
        ge=1,
        le=100,
        description="Maximum number of results to return (1-100)",
    )

    similarity_threshold: float | None = Field(
        default_factory=lambda: float(get_global_default("similarity_threshold", 0.3)),
        ge=0.0,
        le=1.0,
        description="Minimum similarity score for semantic results (0-1)",
    )

    # Query enhancement
    enable_query_rewrite: bool = Field(default=False)
    enable_query_expansion: bool = Field(default=False)
    enable_hyde: bool = Field(default=False)

    # Context expansion
    enable_surrounding_chunks: bool = Field(default=False)
    neighboring_chunks_count: int = Field(default=0, ge=0, le=MAX_NEIGHBORING_CHUNKS)

    # Diversity control
    enable_mmr: bool = Field(default=True)
    mmr_lambda: float = Field(
        default_factory=lambda: float(get_global_mmr_lambda(0.5)),
        ge=0.0,
        le=1.0,
        description="MMR balance: 1.0=max relevance, 0.0=max diversity",
    )

    # Filtering
    metadata_filters: dict[str, Any] | None = Field(default=None)
    filters_sql: str | None = Field(
        default=None,
        max_length=1000,
        description="Deprecated. Raw SQL filters are rejected; use metadata_filters instead.",
    )

    # Fusion / scoring
    alpha: float | None = Field(default=None, ge=0.0, le=1.0)
    vector_weight: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Alias for alpha (Agno-compatible)",
    )
    keyword_weight: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Complement of vector_weight for hybrid search",
    )
    rrf_k: int | None = Field(default=None, ge=1)

    # Freshness
    freshness_boost: bool | None = Field(default=None)
    freshness_half_life_days: float | None = Field(default=None, ge=1.0)

    # Multi-vector fields
    title_alpha: float | None = Field(default=None, ge=0.0, le=1.0)
    field_alphas: dict[str, float] | None = Field(default=None)

    # Reranking — the model is pinned at KB creation. Allowing clients to
    # pick any reranker model per-request is a cost/abuse vector.
    rerank: bool | None = Field(default=None)

    # Optional conversation context for query rewriting. When set alongside
    # enable_query_rewrite=True, the server fetches the last few turns from
    # this conversation and passes them to the rewriter. The caller must
    # have tenant access to the conversation (verified server-side); we
    # never accept client-supplied history because it can't be trusted.
    conversation_id: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _normalize_and_validate(self) -> KBSearchRequest:
        q = self.query.strip()
        if not q:
            raise ValueError("query cannot be empty")
        self.query = q

        _normalize_retrieval_weights(self)
        if self.metadata_filters is not None:
            validate_metadata_filters(self.metadata_filters)
        return self

    def to_search_params(
        self,
        *,
        conversation_history: list[dict[str, Any]] | None = None,
        top_k: int | None = None,
    ) -> SearchParams:
        """Convert an API request into the framework's canonical search params."""
        return _search_params_from_request(self, conversation_history=conversation_history, top_k=top_k)


class MultiKBSearchRequest(KBSearchRequest):
    """Search across multiple KBs and return a single fused list of results."""

    kb_ids: list[str] = Field(..., min_length=1, max_length=25)
    per_kb_limit: int | None = Field(
        default=None,
        ge=1,
        le=100,
        description="Optional per-KB limit (defaults to limit)",
    )


class AgentKBSearchRequest(KBSearchRequest):
    """Agent-scoped KB search uses the same strict contract as tenant-wide search."""


class RetrievalOptions(BaseModel):
    """Optional per-run retrieval overrides for agent chat requests."""

    model_config = ConfigDict(extra="forbid")

    search_type: Literal["semantic", "keyword", "hybrid"] | None = Field(default=None)
    limit: int | None = Field(default=None, ge=1, le=100)
    similarity_threshold: float | None = Field(default=None, ge=0.0, le=1.0)

    enable_query_rewrite: bool | None = Field(default=None)
    enable_query_expansion: bool | None = Field(default=None)
    query_count: StrictInt | None = Field(default=None, ge=1, le=5)
    enable_hyde: bool | None = Field(default=None)
    enable_surrounding_chunks: bool | None = Field(default=None)
    neighboring_chunks_count: int | None = Field(default=None, ge=0, le=MAX_NEIGHBORING_CHUNKS)

    enable_mmr: bool | None = Field(default=None)
    mmr_lambda: float | None = Field(default=None, ge=0.0, le=1.0)

    metadata_filters: dict[str, Any] | None = Field(default=None)
    filters_sql: str | None = Field(default=None, max_length=1000)

    alpha: float | None = Field(default=None, ge=0.0, le=1.0)
    vector_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    keyword_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    rrf_k: int | None = Field(default=None, ge=1)

    freshness_boost: bool | None = Field(default=None)
    freshness_half_life_days: float | None = Field(default=None, ge=1.0)

    title_alpha: float | None = Field(default=None, ge=0.0, le=1.0)
    field_alphas: dict[str, float] | None = Field(default=None)
    rerank: bool | None = Field(default=None)

    @model_validator(mode="after")
    def _normalize_and_validate(self) -> RetrievalOptions:
        _normalize_retrieval_weights(self)

        if (
            self.query_count is not None
            and self.enable_query_expansion is not None
            and self.enable_query_expansion != (self.query_count > 1)
        ):
            raise ValueError("query_count must agree with enable_query_expansion")

        if self.metadata_filters is not None:
            validate_metadata_filters(self.metadata_filters)

        return self

    def to_search_params(
        self,
        *,
        query: str,
        default_top_k: int,
        default_search_type: str,
        default_similarity_threshold: float,
        fallback_enable_query_rewrite: bool,
        conversation_history: list[dict[str, Any]] | None = None,
    ) -> SearchParams:
        """Convert run-scoped retrieval options into canonical SearchParams."""
        return SearchParams(
            query=query,
            top_k=self.limit if self.limit is not None else default_top_k,
            search_type=self.search_type or default_search_type,
            similarity_threshold=(
                self.similarity_threshold if self.similarity_threshold is not None else default_similarity_threshold
            ),
            enable_query_rewrite=(
                self.enable_query_rewrite if self.enable_query_rewrite is not None else fallback_enable_query_rewrite
            ),
            enable_query_expansion=(
                self.query_count > 1 if self.query_count is not None else bool(self.enable_query_expansion)
            ),
            query_processor_config=(
                {"multi_query": {"num_queries": self.query_count - 1, "include_original": True}}
                if self.query_count is not None and self.query_count > 1
                else None
            ),
            enable_hyde=bool(self.enable_hyde),
            enable_surrounding_chunks=bool(self.enable_surrounding_chunks),
            neighboring_chunks_count=self.neighboring_chunks_count or 0,
            enable_mmr=True if self.enable_mmr is None else self.enable_mmr,
            mmr_lambda=self.mmr_lambda if self.mmr_lambda is not None else get_global_mmr_lambda(0.5),
            metadata_filters=self.metadata_filters,
            alpha=self.alpha if self.alpha is not None else 0.5,
            rrf_k=self.rrf_k if self.rrf_k is not None else 60,
            freshness_boost=self.freshness_boost,
            freshness_half_life_days=self.freshness_half_life_days,
            title_alpha=self.title_alpha,
            field_alphas=self.field_alphas,
            rerank=self.rerank,
            conversation_history=conversation_history,
        )


def resolve_agent_retrieval_options(
    defaults: KBRetrievalOptions,
    overrides: RetrievalOptions | None,
    *,
    explicit_query_rewrite: bool | None = None,
) -> RetrievalOptions:
    """Apply explicit run overrides to the executing agent's retrieval defaults."""
    values = defaults.model_dump()
    supplied = overrides.model_dump(exclude_none=True) if overrides is not None else {}
    if explicit_query_rewrite is not None and "enable_query_rewrite" not in supplied:
        supplied["enable_query_rewrite"] = explicit_query_rewrite
    if "enable_query_expansion" in supplied and "query_count" not in supplied:
        del values["query_count"]
    return RetrievalOptions.model_validate(values | supplied)


def _search_params_from_request(
    request: KBSearchRequest | AgentKBSearchRequest,
    *,
    conversation_history: list[dict[str, Any]] | None,
    top_k: int | None,
) -> SearchParams:
    return SearchParams(
        query=request.query,
        top_k=top_k if top_k is not None else request.limit,
        search_type=request.search_type,
        similarity_threshold=request.similarity_threshold,
        enable_query_rewrite=request.enable_query_rewrite or False,
        enable_query_expansion=request.enable_query_expansion,
        enable_hyde=request.enable_hyde,
        enable_surrounding_chunks=request.enable_surrounding_chunks,
        neighboring_chunks_count=request.neighboring_chunks_count,
        enable_mmr=request.enable_mmr,
        mmr_lambda=request.mmr_lambda,
        metadata_filters=request.metadata_filters,
        alpha=request.alpha if request.alpha is not None else 0.5,
        rrf_k=request.rrf_k if request.rrf_k is not None else 60,
        freshness_boost=request.freshness_boost,
        freshness_half_life_days=request.freshness_half_life_days,
        title_alpha=request.title_alpha,
        field_alphas=request.field_alphas,
        rerank=request.rerank,
        conversation_history=conversation_history,
    )
