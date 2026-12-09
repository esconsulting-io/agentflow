"""Knowledge-base retrieval settings: an agent's defaults and the per-run overrides applied over them."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

from config.settings import (
    DEFAULT_RETRIEVAL_SEARCH_TYPE,
    DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
    DEFAULT_RETRIEVAL_TOP_K,
)
from framework.knowledge.metadata_filters import validate_metadata_filters
from framework.knowledge.search_config import MAX_NEIGHBORING_CHUNKS, get_global_mmr_lambda
from framework.knowledge.search_models import ConversationHistoryMessage, SearchParams

KB_RETRIEVAL_LIMIT_MAX = 20

SearchTypeName = Literal["semantic", "keyword", "hybrid"]

_SEARCH_TUNING_FIELDS = (
    "metadata_filters",
    "alpha",
    "rrf_k",
    "freshness_boost",
    "freshness_half_life_days",
    "title_alpha",
    "field_alphas",
    "rerank",
)


class KBRetrievalOptions(BaseModel):
    """An agent's retrieval defaults, used by its automatic retrieval and by its ``retrieval`` tool calls.

    ``enable_query_rewrite``, ``query_count`` and ``enable_hyde`` select the query processing both run.
    """

    model_config = ConfigDict(extra="forbid")

    limit: StrictInt = Field(default=DEFAULT_RETRIEVAL_TOP_K, ge=1, le=KB_RETRIEVAL_LIMIT_MAX)
    neighboring_chunks_count: StrictInt = Field(default=0, ge=0, le=MAX_NEIGHBORING_CHUNKS)
    enable_query_rewrite: StrictBool = False
    query_count: StrictInt = Field(
        default=1,
        ge=1,
        le=5,
        description="Maximum expansion queries including the primary query; rewriting also retains original wording.",
    )
    search_type: SearchTypeName = Field(default=DEFAULT_RETRIEVAL_SEARCH_TYPE)
    enable_hyde: StrictBool = Field(
        default=False,
        description="Also search a hypothetical answer passage generated from the query (one extra LLM call).",
    )


def query_processing_values(
    *,
    enable_query_rewrite: bool,
    query_count: int | None,
    enable_query_expansion: bool,
    enable_hyde: bool,
    conversation_history: list[ConversationHistoryMessage] | None,
) -> dict[str, Any]:
    """The ``SearchParams`` query-processing values of retrieval settings.

    ``query_count`` counts the primary query, so it expands into ``query_count - 1`` variants; ``None`` leaves
    expansion to ``enable_query_expansion``. The history reaches the rewriter only when rewriting is on.
    """
    values: dict[str, Any] = {
        "enable_query_rewrite": enable_query_rewrite,
        "enable_query_expansion": query_count > 1 if query_count is not None else enable_query_expansion,
        "enable_hyde": enable_hyde,
        "conversation_history": conversation_history if enable_query_rewrite else None,
    }
    if query_count is not None and query_count > 1:
        values["query_variant_count"] = query_count - 1
    return values


def search_tuning_values(request: Any) -> dict[str, Any]:
    """The supplied filter, fusion, freshness and reranking values of a search request, for ``SearchParams``.

    Unsupplied values are left out so ``SearchParams`` owns their defaults.
    """
    values = {name: getattr(request, name) for name in _SEARCH_TUNING_FIELDS}
    return {name: value for name, value in values.items() if value is not None}


class RetrievalOptions(BaseModel):
    """Per-run retrieval overrides for agent chat requests.

    ``resolve_agent_retrieval_options`` applies them over the executing agent's ``KBRetrievalOptions``; only a
    resolved value is converted to search parameters.
    """

    model_config = ConfigDict(extra="forbid")

    search_type: SearchTypeName | None = Field(default=None)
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

    alpha: float | None = Field(default=None, ge=0.0, le=1.0)
    rrf_k: int | None = Field(default=None, ge=1)

    freshness_boost: bool | None = Field(default=None)
    freshness_half_life_days: float | None = Field(default=None, ge=1.0)

    title_alpha: float | None = Field(default=None, ge=0.0, le=1.0)
    field_alphas: dict[str, float] | None = Field(default=None)
    rerank: bool | None = Field(default=None)

    @model_validator(mode="after")
    def _validate(self) -> RetrievalOptions:
        if (
            self.query_count is not None
            and self.enable_query_expansion is not None
            and self.enable_query_expansion != (self.query_count > 1)
        ):
            raise ValueError("query_count must agree with enable_query_expansion")
        if self.metadata_filters is not None:
            validate_metadata_filters(self.metadata_filters)
        return self

    def _resolved(self, name: str) -> Any:
        value = getattr(self, name)
        if value is None:
            raise ValueError(f"retrieval option {name!r} is unresolved; apply resolve_agent_retrieval_options first")
        return value

    @property
    def context_chunk_limit(self) -> int:
        """Most chunks per KB packed into the model input: each hit with its neighbouring chunks."""
        limit = min(self._resolved("limit"), KB_RETRIEVAL_LIMIT_MAX)
        return limit * (1 + 2 * self._resolved("neighboring_chunks_count"))

    def to_search_params(
        self, *, query: str, conversation_history: list[ConversationHistoryMessage] | None
    ) -> SearchParams:
        """Search parameters for resolved options; the history reaches the rewriter only when rewriting is on."""
        neighboring_chunks_count = self._resolved("neighboring_chunks_count")
        return SearchParams(
            query=query,
            top_k=self._resolved("limit"),
            search_type=self._resolved("search_type"),
            similarity_threshold=(
                self.similarity_threshold
                if self.similarity_threshold is not None
                else DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD
            ),
            **query_processing_values(
                enable_query_rewrite=self._resolved("enable_query_rewrite"),
                query_count=self.query_count,
                enable_query_expansion=bool(self.enable_query_expansion),
                enable_hyde=bool(self.enable_hyde),
                conversation_history=conversation_history,
            ),
            enable_surrounding_chunks=bool(self.enable_surrounding_chunks) or neighboring_chunks_count > 0,
            neighboring_chunks_count=neighboring_chunks_count,
            enable_mmr=True if self.enable_mmr is None else self.enable_mmr,
            mmr_lambda=self.mmr_lambda if self.mmr_lambda is not None else get_global_mmr_lambda(),
            **search_tuning_values(self),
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
