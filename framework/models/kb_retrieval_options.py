"""Agent-owned defaults for automatic knowledge-base retrieval."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from config.settings import (
    DEFAULT_RETRIEVAL_SEARCH_TYPE,
    DEFAULT_RETRIEVAL_TOP_K,
)
from framework.knowledge.search_config import MAX_NEIGHBORING_CHUNKS


class KBRetrievalOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: StrictInt = Field(default=DEFAULT_RETRIEVAL_TOP_K, ge=1, le=20)
    neighboring_chunks_count: StrictInt = Field(default=0, ge=0, le=MAX_NEIGHBORING_CHUNKS)
    enable_query_rewrite: StrictBool = False
    query_count: StrictInt = Field(
        default=1,
        ge=1,
        le=5,
        description="Maximum expansion queries including the primary query; rewriting also retains original wording.",
    )
    search_type: Literal["semantic", "hybrid", "keyword"] = Field(default=DEFAULT_RETRIEVAL_SEARCH_TYPE)

    @property
    def context_chunk_limit(self) -> int:
        return self.limit * (1 + 2 * self.neighboring_chunks_count)
