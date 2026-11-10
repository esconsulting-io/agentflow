"""
LLM-based query rewriting for better retrieval with conversation context.
Verified: Works with LiteLLM multi-provider interface
"""

from typing import Any

from framework.context.tool_context import get_tenant_id
from framework.llm.model_registry import background_reasoning_for_model
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

QUERY_REWRITE_MAX_TOKENS = 120


# Bound the history we send to the rewriter; older turns add noise and cost.
_HISTORY_TURN_BUDGET = 6
_PER_MESSAGE_CHAR_CAP = 500


def _format_history(history: list[dict[str, Any]]) -> str:
    """Flatten messages into a readable transcript within the turn + char budgets.

    The history is constructed internally by the conversation service and
    always emits dicts shaped as ``{"role": str, "content": str, ...}``.
    Assistant turns whose only payload is ``tool_calls`` carry no ``content``
    key and are skipped (no text to summarize). Anything else (missing
    ``role``, non-string ``content``) is an upstream bug — let it raise.
    """
    lines: list[str] = []
    for msg in history[-_HISTORY_TURN_BUDGET:]:
        role = msg["role"]
        content = msg.get("content")
        if not content:
            continue
        content = content.strip()
        if not content:
            continue
        if len(content) > _PER_MESSAGE_CHAR_CAP:
            content = content[:_PER_MESSAGE_CHAR_CAP] + "…"
        lines.append(f"{role.capitalize()}: {content}")
    return "\n".join(lines)


class LLMQueryRewriter:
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

        from framework.prompts.templates import QUERY_REWRITE_PROMPT as DEFAULT_QUERY_REWRITE_PROMPT
        from framework.services.tenant_llm_service import resolve_task_model

        prompt = DEFAULT_QUERY_REWRITE_PROMPT.format(history=formatted_history, query=query)

        try:
            resolved = await resolve_task_model("retrieval query rewriting")
            completion = await self.llm_service.create_chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=resolved.model,
                max_tokens=QUERY_REWRITE_MAX_TOKENS,
                stream=False,
                # Pin background reasoning explicitly: this helper must never inherit a
                # chat-path reasoning default, whose change would silently move its
                # cost and latency budget.
                reasoning=background_reasoning_for_model(resolved.model),
                tenant_id=get_tenant_id(),
                _resolved_model=resolved,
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
