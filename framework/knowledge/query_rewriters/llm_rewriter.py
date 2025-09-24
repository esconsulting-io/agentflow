from typing import Any

# LLMService imported lazily to avoid circular imports
from framework.logging.enhanced_logger import get_logger
from framework.prompts.system_prompts import DEFAULT_QUERY_REWRITE_PROMPT
from framework.llm.llm_service import LLMService

from ..base import BaseQueryRewriter

logger = get_logger()


class LLMQueryRewriter(BaseQueryRewriter):
    """
    Uses an LLM to rewrite queries for better retrieval performance.
    """

    def __init__(self, llm_service: "LLMService"):
        self.llm_service = llm_service

    def _format_history(self, history: list[dict[str, Any]]) -> str:
        if not history:
            return "No history."

        formatted = []
        for msg in history:
            role = msg.get("role", "unknown").capitalize()
            content = msg.get("content", "")
            formatted.append(f"{role}: {content}")
        return "\n".join(formatted)

    async def rewrite(
        self, query: str, history: list[dict[str, Any]] | None = None
    ) -> str:
        """
        Rewrites the query using the conversation history.
        """
        formatted_history = self._format_history(history or [])

        prompt = DEFAULT_QUERY_REWRITE_PROMPT.format(
            history=formatted_history, query=query
        )

        try:
            # Use default model from settings
            from config.settings import DEFAULT_AGENT_LLM_MODEL
            
            completion = await self.llm_service.create_chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=DEFAULT_AGENT_LLM_MODEL,
                temperature=0.0,
                max_tokens=100,
                stream=False,
            )
            rewritten_query = completion.choices[0].message.content.strip()
            return rewritten_query if rewritten_query else query
        except Exception as e:
            logger.warning(f"Error during query rewrite: {e}")
            # Fallback to the original query on error
            return query
