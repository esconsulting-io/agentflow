"""Knowledge-base retrieval settings: defaults for the agent's search tool."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from agentflow_core.config.settings import (
    DEFAULT_RETRIEVAL_SEARCH_TYPE,
    DEFAULT_RETRIEVAL_TOP_K,
)
from agentflow_core.knowledge.search_config import MAX_NEIGHBORING_CHUNKS
from agentflow_core.knowledge.search_models import ConversationHistoryMessage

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
    """An agent's retrieval defaults, used by its ``retrieval`` tool calls.

    ``enable_query_rewrite``, ``query_count`` and ``enable_hyde`` control query processing.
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
