"""Request models for the ``/knowledge-bases`` search routes."""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from agentflow_core.knowledge.kb_retrieval_options import search_tuning_values
from agentflow_core.knowledge.metadata_filters import validate_metadata_filters
from agentflow_core.knowledge.search_config import MAX_NEIGHBORING_CHUNKS, get_global_default, get_global_mmr_lambda
from agentflow_core.knowledge.search_models import ConversationHistoryMessage, SearchParams


def _unique_knowledge_base_ids(kb_ids: list[UUID]) -> list[UUID]:
    if len(set(kb_ids)) != len(kb_ids):
        raise ValueError("kb_ids must be unique")
    return kb_ids


SelectedKnowledgeBaseIds = Annotated[
    list[UUID], Field(min_length=1, max_length=25), AfterValidator(_unique_knowledge_base_ids)
]
"""Between 1 and 25 distinct knowledge-base IDs selected for one request."""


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
        default_factory=lambda: str(get_global_default("search_type")),
        description="Search type",
    )

    limit: int = Field(
        default_factory=lambda: int(get_global_default("top_k")),
        ge=1,
        le=100,
        description="Maximum number of results to return (1-100)",
    )

    similarity_threshold: float | None = Field(
        default_factory=lambda: float(get_global_default("similarity_threshold")),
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
        default_factory=get_global_mmr_lambda,
        ge=0.0,
        le=1.0,
        description="MMR balance: 1.0=max relevance, 0.0=max diversity",
    )

    # Filtering
    metadata_filters: dict[str, Any] | None = Field(default=None)

    # Fusion / scoring
    alpha: float | None = Field(default=None, ge=0.0, le=1.0, description="Semantic weight in hybrid fusion (0-1)")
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

        if self.metadata_filters is not None:
            validate_metadata_filters(self.metadata_filters)
        return self

    def to_search_params(self, *, conversation_history: list[ConversationHistoryMessage] | None) -> SearchParams:
        """Convert an API request into the framework's canonical search params."""
        return SearchParams(
            query=self.query,
            top_k=self.limit,
            search_type=self.search_type,
            similarity_threshold=self.similarity_threshold,
            enable_query_rewrite=self.enable_query_rewrite,
            enable_query_expansion=self.enable_query_expansion,
            enable_hyde=self.enable_hyde,
            enable_surrounding_chunks=self.enable_surrounding_chunks or self.neighboring_chunks_count > 0,
            neighboring_chunks_count=self.neighboring_chunks_count,
            enable_mmr=self.enable_mmr,
            mmr_lambda=self.mmr_lambda,
            conversation_history=conversation_history,
            **search_tuning_values(self),
        )


class MultiKBSearchRequest(KBSearchRequest):
    """Search across one or more KBs and return a single fused list of results."""

    kb_ids: SelectedKnowledgeBaseIds
    per_kb_limit: int | None = Field(
        default=None,
        ge=1,
        le=100,
        description="Depth of each ranked list before fusion (defaults to limit)",
    )
