"""Memory recall shapes and the fusion of the hybrid archival search.

Archival recall blends two branches over the ``memories`` table (their SQL lives in
``framework.database._memory_mixin``):

* a **semantic** branch — cosine similarity against ``content_embedding``,
  floored by ``min_score`` (the same pre-fusion threshold KB hybrid search
  applies to its semantic candidates), and
* a **keyword** branch — ``ts_rank`` FTS scoring.

Both branches are wrapped as lightweight ``Document``s and combined with the
shared ``reciprocal_rank_fusion`` used by the knowledge base, so memory
reuses one fusion implementation instead of forking it. The empty-query "return
all" view skips the semantic branch and uses the keyword branch's deterministic
scope-then-recency ordering alone.
"""

from dataclasses import dataclass, replace
from datetime import datetime
import json
from typing import Any, Literal

# NOTE: the knowledge-base ``Document`` / ``reciprocal_rank_fusion`` imports are
# deferred into ``fuse_archival_matches`` on purpose. This module is imported by
# the database layer (``framework.database._memory_mixin``) during connection
# bootstrap; keeping it free of top-level KB imports avoids coupling that
# bootstrap to the heavier knowledge/embedder import graph.


@dataclass(frozen=True, kw_only=True)
class MemoryRecallMatch:
    """One ranked memory row from a recall query (archival or core).

    ``score`` is the per-row relevance score for the path that produced it (RRF in the hybrid path, ``ts_rank`` in
    the keyword-only core path, 1.0 in the empty-query listing) and is not comparable across paths.
    """

    id: str
    scope: Literal["user", "agent"]
    agent_id: str | None
    kind: Literal["core", "archival"]
    content: str
    score: float
    updated_at: datetime
    source_conversation_id: str | None = None
    valid_until: datetime | None = None


ArchivalSearchMode = Literal["hybrid", "list"]


class MemorySearchUnavailable(RuntimeError):
    """Semantic memory search could not run because the recall query could not be embedded."""


@dataclass(frozen=True, kw_only=True)
class ArchivalRecall:
    """Ranked archival matches plus the search that produced them.

    ``search`` is ``hybrid`` when the semantic and keyword branches were fused, and ``list`` for the empty-query
    view-all ordering.
    """

    matches: list[MemoryRecallMatch]
    search: ArchivalSearchMode


@dataclass(frozen=True, kw_only=True)
class CoreRecall:
    """Core memories matching a query (every core memory for an empty query), and whether any core memory exists."""

    matches: list[MemoryRecallMatch]
    stored: bool


@dataclass(frozen=True, kw_only=True)
class MemoryListingPage:
    """One bounded page of active memories visible to the current agent, across both kinds."""

    matches: list[MemoryRecallMatch]
    next_offset: int | None
    stored: bool


def build_archival_recall_items(matches: list[MemoryRecallMatch]) -> list[dict[str, Any]]:
    """Project ranked matches into the runtime archival-recall contract."""
    return [
        {
            "id": match.id,
            "content": match.content,
            "source_conversation_id": match.source_conversation_id,
            "scope": match.scope,
            "agent_id": match.agent_id,
        }
        for match in matches
    ]


def build_archival_memory_block(recall_items: list[dict[str, Any]]) -> str | None:
    """Render recalled archival memories for the agent prompt."""
    if not recall_items:
        return None
    from framework.prompts.system_context import (  # noqa: PLC0415  # LAYER-1: prompts.system_context imports framework.memory back (cycle)
        data_provenance_disclosure,
        named_context_block,
    )

    body = data_provenance_disclosure(
        json.dumps(recall_items, ensure_ascii=False),
        source="recalled memory",
    )
    return named_context_block("archival_memory", body)


def build_archival_recall_metadata(
    recall_items: list[dict[str, Any]],
    *,
    owner_user_id: str | None,
) -> dict[str, Any] | None:
    """Build owner-scoped timeline metadata for recalled archival memories."""
    if not recall_items:
        return None
    if not isinstance(owner_user_id, str) or not owner_user_id or owner_user_id != owner_user_id.strip():
        raise ValueError("Archival recall metadata requires a canonical owner user id")
    return {
        "archival_recall": {
            "owner_user_id": owner_user_id,
            "count": len(recall_items),
            "memories": [
                {
                    "id": item["id"],
                    "content": item["content"],
                    "source_conversation_id": item["source_conversation_id"],
                }
                for item in recall_items
            ],
        }
    }


def fuse_archival_matches(
    semantic_matches: list[MemoryRecallMatch],
    keyword_matches: list[MemoryRecallMatch],
    *,
    limit: int,
) -> list[MemoryRecallMatch]:
    """Fuse the semantic and keyword branches via Reciprocal Rank Fusion.

    Each branch is wrapped as ``Document``s keyed by ``memory_id`` so the shared
    KB fusion can rank them. Fusion only needs each doc's id (for ranking) and
    content; the fused order is mapped back onto the original matches (each row's
    canonical scope/kind/agent/updated_at), with the RRF score replacing the
    per-branch relevance score. The result is truncated to ``limit``.
    """
    from framework.knowledge.base import (  # noqa: PLC0415  # LAYER-1: knowledge.base reaches framework.memory.recall back through its search mixins
        Document,
    )
    from framework.knowledge.mixins.result_fusion import (  # noqa: PLC0415  # LAYER-1: knowledge.mixins.result_fusion reaches framework.memory.recall back
        reciprocal_rank_fusion,
    )

    matches_by_id: dict[str, MemoryRecallMatch] = {}

    def _wrap(matches: list[MemoryRecallMatch]) -> list[tuple[Document, float]]:
        wrapped: list[tuple[Document, float]] = []
        for match in matches:
            matches_by_id.setdefault(match.id, match)
            wrapped.append((Document(id=match.id, content=match.content), match.score))
        return wrapped

    fused = reciprocal_rank_fusion(
        [("semantic", 1.0, _wrap(semantic_matches)), ("keyword", 1.0, _wrap(keyword_matches))]
    )

    return [replace(matches_by_id[document.id], score=float(rrf_score)) for document, rrf_score in fused[:limit]]
