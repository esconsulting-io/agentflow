"""Prepare a delegated agent's own authorized knowledge context."""

import asyncio
from typing import Any

from framework.execution.runtime_context import RuntimeContext
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams
from framework.logging.enhanced_logger import get_logger
from framework.prompts.context_aggregation import build_llm_input_with_context_tags
from framework.prompts.system_context import named_context_block


async def prepare_delegated_knowledge(agent_id: str | None, query: str, context: RuntimeContext) -> None:
    # Reuse the explicit tool's assignment/read/scope checks. Authorization
    # failures stay fatal; only the search itself is best effort.
    from tools.internal.retrieval import _resolve_searchable_knowledge_bases

    if agent_id is None or context.knowledge_bases == []:
        context.knowledge_bases = []
        return
    resolution = await _resolve_searchable_knowledge_bases(context.knowledge_bases, agent_id=agent_id)
    available = resolution.knowledge_bases
    if resolution.load_failures:
        context.add_user_prompt_blocks(
            reminders=[
                named_context_block(
                    "context_loading_warning", "Some knowledge bases could not be loaded for this turn."
                )
            ]
        )
    if context.knowledge_bases is not None:
        available = [kb for kb in available if kb.id in context.knowledge_bases]
    context.knowledge_bases = [kb.id for kb in available]
    if not available or context.retrieval_mode == "tool_calls":
        return
    try:
        result: dict[str, Any] = await asyncio.wait_for(
            search_multiple_kbs(knowledge_bases=available, params=SearchParams(query=query, top_k=5), limit=5),
            timeout=10.0,
        )
    except Exception:  # noqa: BLE001 - Match chat preparation: authorized search is best effort.
        get_logger().warning(
            "Delegated knowledge search failed", event="knowledge.delegated_search_failed", exc_info=True
        )
        context.add_user_prompt_blocks(
            reminders=[
                named_context_block("context_loading_warning", "Knowledge bases could not be searched for this turn.")
            ]
        )
        return
    if result.get("results"):
        context.add_user_prompt_blocks(
            prefixes=[
                named_context_block(
                    "delegated_knowledge", build_llm_input_with_context_tags(message="", kb_results=result).llm_input
                )
            ]
        )
