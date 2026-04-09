"""
LLM-based query rewriting for better retrieval with conversation context.
Verified: Works with LiteLLM multi-provider interface
"""

from typing import Any

from framework.context.tool_context import get_tenant_id
from framework.knowledge.base import BaseQueryRewriter
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class LLMQueryRewriter(BaseQueryRewriter):
    """Rewrites queries using LLM to incorporate conversation history."""

    def __init__(self, llm_service):
        self.llm_service = llm_service

    async def rewrite(self, query: str, history: list[dict[str, Any]] | None = None) -> str:
        if not history:
            return query

        from config.settings import DEFAULT_AGENT_LLM_MODEL
        from framework.prompts.templates import QUERY_REWRITE_PROMPT as DEFAULT_QUERY_REWRITE_PROMPT

        formatted_history = "\n".join(
            f"{msg.get('role', 'unknown').capitalize()}: {msg.get('content', '')}" for msg in history
        )

        prompt = DEFAULT_QUERY_REWRITE_PROMPT.format(history=formatted_history, query=query)

        try:
            completion = await self.llm_service.create_chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=DEFAULT_AGENT_LLM_MODEL,
                temperature=0.0,
                max_tokens=100,
                stream=False,
                tenant_id=get_tenant_id(),
            )
            rewritten = completion.choices[0].message.content.strip()
            return rewritten if rewritten else query
        except Exception as e:  # noqa: BLE001 — query rewriting is optional; degrade to original query
            logger.warning(f"Query rewrite failed: {e}")
            return query
