"""
Knowledge Base prompts for query processing and retrieval.

All LLM-based query processors (multi-query expansion, HyDE) use JSON-schema
response_formats, so these prompts describe only CONTENT expectations —
format/structure rules live in the schemas.
"""

from textwrap import dedent

# Multi-query expansion prompt. Paired with a json_schema response_format
# (see MultiQueryProcessor) so the model returns {"queries": [...]} directly.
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

# Contextual retrieval prompts (based on Anthropic's research).
# Used during chunk ingestion, not query-time processing — free-form text
# responses are fine here because the output is embedded directly.

DOCUMENT_CONTEXT_PROMPT = dedent(
    """\
<document>
{doc_content}
</document>"""
)

CHUNK_CONTEXT_PROMPT = dedent(
    """\
Here is the chunk we want to situate within the whole document:

<chunk>
{chunk_content}
</chunk>

Please give a short succinct context to situate this chunk within the overall \
document for the purposes of improving search retrieval of the chunk. Answer \
only with the succinct context and nothing else."""
)

__all__ = [
    "MULTI_QUERY_EXPANSION_PROMPT",
    "HYDE_PROMPT",
    "DOCUMENT_CONTEXT_PROMPT",
    "CHUNK_CONTEXT_PROMPT",
]
