"""
Knowledge Base prompts for query processing and retrieval.

All LLM-based query processors (multi-query expansion, HyDE) use JSON-schema
response_formats, so these prompts describe only CONTENT expectations —
format/structure rules live in the schemas.
"""

from textwrap import dedent

# Multi-query expansion prompt. Paired with a json_schema response_format
# (framework/knowledge/query_processing.py) so the model returns {"queries": [...]} directly.
MULTI_QUERY_EXPANSION_PROMPT = dedent(
    """\
You are a retrieval assistant. Generate {num_queries} diverse alternative \
queries for the user's question to improve recall.

Each alternative should approach the question from a different angle — \
rephrasing, a narrower sub-question, a broader framing, a synonym-rich \
variant, or a related-concept pivot. Do NOT repeat the original wording \
verbatim.

Original question: {question}"""
)

# HyDE (Hypothetical Document Embedding) prompt. Paired with a json_schema
# response_format so the model returns {"passage": "..."}; no chatty prefix
# cleanup on our side.
HYDE_PROMPT = dedent(
    """\
Generate a hypothetical document passage that would directly answer the \
question below. Write it as if it were extracted from a real source \
document — detailed, informative, no preamble, no meta commentary.

Question: {question}"""
)

__all__ = [
    "MULTI_QUERY_EXPANSION_PROMPT",
    "HYDE_PROMPT",
]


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
