"""
Prompt templates for agent capabilities.
"""

from textwrap import dedent

QUERY_REWRITE_PROMPT = dedent(
    """\
Given the conversation history and the current user query, rewrite the query \
to be more specific and standalone for better document retrieval.

Conversation History:
{history}

Current Query:
{query}

Rewrite the query to be self-contained and optimized for searching relevant \
documents. Include important context from the conversation history if relevant.

Return only the rewritten query, no additional text.
"""
)

__all__ = [
    "QUERY_REWRITE_PROMPT",
]
