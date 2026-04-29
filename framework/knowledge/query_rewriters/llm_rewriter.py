"""
LLM-based query rewriting for better retrieval with conversation context.
Verified: Works with LiteLLM multi-provider interface
"""

from typing import Any

from framework.context.tool_context import get_tenant_id
from framework.knowledge.base import BaseQueryRewriter
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


# Bound the history we send to the rewriter; older turns add noise and cost.
_HISTORY_TURN_BUDGET = 6
_PER_MESSAGE_CHAR_CAP = 500


def _format_history(history: list[dict[str, Any]]) -> str:
    """Flatten messages into a readable transcript within the turn + char budgets.

    Handles Anthropic-style content blocks (list of {type, text} dicts) by
    joining their text parts, so the same history payload works across
    providers without the caller having to pre-flatten. Skips any malformed
    entry — optional enrichment shouldn't 500 the search on bad input.
    """
    lines: list[str] = []
    for msg in history[-_HISTORY_TURN_BUDGET:]:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "unknown")
        content = msg.get("content")
        if isinstance(content, list):
            content = " ".join(
                block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text"
            )
        if not isinstance(content, str):
            continue
        content = content.strip()
        if not content:
            continue
        if len(content) > _PER_MESSAGE_CHAR_CAP:
            content = content[:_PER_MESSAGE_CHAR_CAP] + "…"
        lines.append(f"{role.capitalize()}: {content}")
    return "\n".join(lines)


class LLMQueryRewriter(BaseQueryRewriter):
    """Rewrites queries using LLM to incorporate conversation history.

    Safe defaults: if no history, no llm_service, or a transient failure,
    the original query is returned unchanged. Bounded rewrite length
    (caller's query length × 5, min 300 chars) guards against runaway
    completions.
    """

    def __init__(self, llm_service):
        self.llm_service = llm_service

    async def rewrite(self, query: str, history: list[dict[str, Any]] | None = None) -> str:
        if not query or not history or self.llm_service is None:
            return query

        formatted_history = _format_history(history)
        if not formatted_history:
            return query

        from config.settings import DEFAULT_AGENT_LLM_MODEL
        from framework.prompts.templates import QUERY_REWRITE_PROMPT as DEFAULT_QUERY_REWRITE_PROMPT

        prompt = DEFAULT_QUERY_REWRITE_PROMPT.format(history=formatted_history, query=query)

        try:
            completion = await self.llm_service.create_chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=DEFAULT_AGENT_LLM_MODEL,
                temperature=0.0,
                max_tokens=120,
                stream=False,
                tenant_id=get_tenant_id(),
                model_use_case="query_rewrite",
            )
        except Exception as e:  # noqa: BLE001 — query rewriting is optional; degrade to original query
            logger.warning(f"Query rewrite failed: {e}")
            return query

        try:
            rewritten = (completion.choices[0].message.content or "").strip()
        except (AttributeError, IndexError):
            return query

        # Guard against empty or runaway outputs. We don't try to detect
        # chatty prefixes — the prompt instructs "return only the query"
        # and a misbehaving model's output is still usable as a search
        # query; the bigger risk is an unbounded completion.
        if not rewritten or len(rewritten) > max(len(query) * 5, 300):
            return query
        return rewritten
