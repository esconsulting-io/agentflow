"""
Pydantic models for Knowledge Base endpoints.

These are kept in a small, router-free module so they can be reused across:
- /api/knowledge-bases/*
- /agent/*/kb/*
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from framework.knowledge.search_config import get_global_default, get_global_mmr_lambda
from framework.knowledge.search_models import SearchParams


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
    neighboring_chunks_count: int = Field(default=0, ge=0, le=10)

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

        if self.filters_sql:
            if self.filters_sql.strip():
                raise ValueError("filters_sql is no longer supported; use metadata_filters instead")
            self.filters_sql = None

        # Treat a non-zero neighboring_chunks_count as enabling surrounding chunks.
        if self.neighboring_chunks_count > 0:
            self.enable_surrounding_chunks = True

        # alpha and vector_weight are aliases. If both are provided they
        # must agree; otherwise mirror whichever one was set.
        if self.alpha is not None and self.vector_weight is not None:
            if abs(float(self.alpha) - float(self.vector_weight)) > 1e-9:
                raise ValueError("alpha and vector_weight must match when both are provided")
        elif self.alpha is not None:
            self.vector_weight = float(self.alpha)
        elif self.vector_weight is not None:
            self.alpha = float(self.vector_weight)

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


class AgentKBSearchRequest(BaseModel):
    """Legacy-compatible request model for agent-scoped KB search."""

    query: str = Field(min_length=1)
    limit: int = 10
    similarity_threshold: float = 0.3
    search_type: str = "hybrid"
    enable_query_rewrite: bool | None = None
    enable_query_expansion: bool = False
    enable_hyde: bool = False
    enable_surrounding_chunks: bool = False
    neighboring_chunks_count: int = 1
    enable_mmr: bool = False
    mmr_lambda: float = 0.7
    metadata_filters: dict[str, Any] | None = None
    filters_sql: str | None = None
    alpha: float | None = None
    rrf_k: int | None = None
    freshness_boost: float | None = None
    freshness_half_life_days: float | None = None
    title_alpha: float | None = None
    field_alphas: dict[str, float] | None = None
    rerank: bool | None = None
    conversation_id: str | None = None

    @model_validator(mode="after")
    def _reject_raw_sql_filters(self) -> AgentKBSearchRequest:
        if self.filters_sql:
            if self.filters_sql.strip():
                raise ValueError("filters_sql is no longer supported; use metadata_filters instead")
            self.filters_sql = None
        return self

    def to_search_params(
        self,
        *,
        conversation_history: list[dict[str, Any]] | None = None,
        top_k: int | None = None,
    ) -> SearchParams:
        """Convert an agent-scoped request into the framework's canonical search params."""
        return _search_params_from_request(self, conversation_history=conversation_history, top_k=top_k)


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
        filters_sql=request.filters_sql,
        alpha=request.alpha if request.alpha is not None else 0.5,
        rrf_k=request.rrf_k if request.rrf_k is not None else 60,
        freshness_boost=request.freshness_boost,
        freshness_half_life_days=request.freshness_half_life_days,
        title_alpha=request.title_alpha,
        field_alphas=request.field_alphas,
        rerank=request.rerank,
        conversation_history=conversation_history,
    )
