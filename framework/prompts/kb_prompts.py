"""
Knowledge Base prompts for query processing and retrieval.

This module centralizes all prompts used by the Knowledge Base system,
including query expansion, contextual retrieval, and related functionality.
"""

from textwrap import dedent

# Multi-query expansion prompt for generating diverse query variants
MULTI_QUERY_EXPANSION_PROMPT = dedent(
    """\
You are a retrieval assistant. Generate {num_queries} diverse alternative queries \
for the user's question to improve recall.

Rules:
- Return EXACTLY {num_queries} lines
- Each line is ONE alternative query
- NO numbering, NO bullets, NO explanations
- Do NOT repeat the original wording verbatim

Original question:
{question}

Output (newline-separated, exactly {num_queries} lines):"""
)

# Contextual retrieval prompts (based on Anthropic's research)
# These help situate a chunk within its source document for better retrieval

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

# HyDE (Hypothetical Document Embedding) prompt
HYDE_PROMPT = dedent(
    """\
Given the following question, generate a hypothetical document passage that \
would directly answer this question. The passage should be detailed and \
informative, written as if it were from a real document.

Question: {question}

Hypothetical document passage:"""
)

# Query decomposition prompt for breaking complex queries into sub-queries
QUERY_DECOMPOSITION_PROMPT = dedent(
    """\
Break down the following complex question into simpler sub-questions that can be answered independently:

Question: {question}

Return each sub-question on a separate line, with no numbering or bullets."""
)

# Step-back prompting for generating broader conceptual queries
STEP_BACK_PROMPT = dedent(
    """\
Given the following specific question, generate a more general, conceptual \
question that would help provide background context:

Specific question: {question}

Generate a broader question that addresses the underlying concepts or principles:"""
)

__all__ = [
    "MULTI_QUERY_EXPANSION_PROMPT",
    "DOCUMENT_CONTEXT_PROMPT",
    "CHUNK_CONTEXT_PROMPT",
    "HYDE_PROMPT",
    "QUERY_DECOMPOSITION_PROMPT",
    "STEP_BACK_PROMPT",
]
