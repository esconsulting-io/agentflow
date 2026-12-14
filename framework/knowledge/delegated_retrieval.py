"""Prepare a delegated agent's own authorized knowledge context."""

import asyncio

from framework.context.system_context import named_context_block
from framework.execution.runtime_context import RuntimeContext
from framework.knowledge.automatic_search import search_loaded_knowledge_bases
from framework.knowledge.kb_lookup import resolve_knowledge_base_records
from framework.knowledge.kb_retrieval_options import KBRetrievalOptions, resolve_agent_retrieval_options
from framework.knowledge.run_access import readable_run_knowledge_bases
from framework.logging.enhanced_logger import get_logger
from framework.prompts.context_aggregation import build_llm_input_with_context_tags

DELEGATED_SEARCH_TIMEOUT_SECONDS = 10.0


async def prepare_delegated_knowledge(
    agent_id: str | None,
    retrieval_options: KBRetrievalOptions,
    query: str,
    context: RuntimeContext,
    *,
    model: str | None = None,
) -> None:
    """Narrow ``context.knowledge_bases`` to the KBs this delegated run may read and inject a search over them.

    The search uses the delegated agent's own retrieval options. Authorization and eval knowledge-binding failures
    stay fatal; a KB that fails to load and the search itself are best effort, each with a warning.
    """
    if agent_id is None or context.knowledge_bases == []:
        context.knowledge_bases = []
        return
    records = await readable_run_knowledge_bases(context.knowledge_bases, agent_id=agent_id)
    context.knowledge_bases = [str(record.id) for record in records]
    if context.retrieval_mode == "tool_calls":
        return
    knowledge_bases, load_failures = await resolve_knowledge_base_records(records)
    if load_failures:
        context.add_user_prompt_blocks(
            reminders=[
                named_context_block(
                    "context_loading_warning", "Some knowledge bases could not be loaded for this turn."
                )
            ]
        )
    if not knowledge_bases:
        return
    options = resolve_agent_retrieval_options(retrieval_options, None)
    try:
        results = await asyncio.wait_for(
            search_loaded_knowledge_bases(knowledge_bases, query=query, options=options, conversation_history=None),
            timeout=DELEGATED_SEARCH_TIMEOUT_SECONDS,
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
    if results is not None and results["search_metadata"].get("errors"):
        context.add_user_prompt_blocks(
            reminders=[
                named_context_block(
                    "context_loading_warning", "Some knowledge bases could not be searched for this turn."
                )
            ]
        )
    if results is not None and results["results"]:
        packed = build_llm_input_with_context_tags(
            message="", model=model, kb_results=results, max_kb_results_per_kb=options.context_chunk_limit
        )
        if packed.kb_results_included:
            # The packer escapes each source field. Preserve the framework's nested markup.
            context.add_user_prompt_blocks(
                prefixes=[f"<delegated_knowledge>\n{packed.llm_input}\n</delegated_knowledge>"]
            )
