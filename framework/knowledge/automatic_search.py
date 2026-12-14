"""Automatic knowledge-base search: the passages retrieved for a turn before the model runs.

Chat, prompt preview and delegated sub-agent runs all search through ``automatic_knowledge_search`` with the
executing agent's resolved retrieval options.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from framework.knowledge.kb_lookup import (
    KnowledgeBaseLoadFailure,
    list_agent_knowledge_base_records,
    resolve_knowledge_base_records,
)
from framework.knowledge.kb_retrieval_options import RetrievalOptions
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import ConversationHistoryMessage


@dataclass(frozen=True, slots=True)
class AutomaticKnowledgeSearch:
    """The search result (including partial failures), and the authorized KBs that could not be loaded."""

    results: dict[str, Any] | None
    load_failures: tuple[KnowledgeBaseLoadFailure, ...]


async def automatic_knowledge_search(
    *,
    kb_ids: Sequence[str],
    query: str,
    options: RetrievalOptions,
    conversation_history: list[ConversationHistoryMessage] | None,
) -> AutomaticKnowledgeSearch:
    """Search the already-authorized ``kb_ids`` with ``options`` resolved for the executing agent."""
    records = await list_agent_knowledge_base_records(agent_id=None, kb_ids=kb_ids)
    knowledge_bases, load_failures = await resolve_knowledge_base_records(records)
    results = await search_loaded_knowledge_bases(
        knowledge_bases, query=query, options=options, conversation_history=conversation_history
    )
    return AutomaticKnowledgeSearch(results, tuple(load_failures))


async def search_loaded_knowledge_bases(
    knowledge_bases: Sequence[KnowledgeBase],
    *,
    query: str,
    options: RetrievalOptions,
    conversation_history: list[ConversationHistoryMessage] | None,
) -> dict[str, Any] | None:
    """The fused search, or ``None`` when nothing matched and no search failed."""
    if not knowledge_bases:
        return None
    params = options.to_search_params(query=query, conversation_history=conversation_history)
    result = await search_multiple_kbs(knowledge_bases=list(knowledge_bases), params=params, limit=params.top_k)
    return result if result["results"] or result["search_metadata"].get("errors") else None
