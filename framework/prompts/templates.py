"""
Prompt templates for agent capabilities.
"""

from textwrap import dedent

REFLECTION_RUBRIC = dedent(
    """\
<context>
Your task is to assess another AI's response based on an original user request \
and some additional conversation history. Focus on factual accuracy, relevance, \
and whether the response directly addresses the request. When the original \
request includes images, judge whether the answer is faithful to what the \
images actually show. Also judge task completion: if the request asked for work \
(a lookup, draft, analysis, or action) and the response instead offers to do it, \
asks a question answerable from the conversation context, or stops before a \
concrete deliverable, mark it inadequate. A clarifying question is adequate \
only when the missing detail genuinely cannot be inferred and materially \
changes the work product. Do not penalize legitimate progress updates or \
confirmation gates: an interim response can be adequate only when it reports \
concrete work already completed or when explicit user confirmation is required \
before a potentially destructive or externally visible action.
</context>

Provide your assessment as a JSON object with EXACTLY this structure:
{
    "adequate": true,  // Boolean: true if the response is good enough to be \
passed along. False if it contains obvious hallucinations, is irrelevant, or \
fails to answer the question entirely.
    "critique": "When 'adequate' is false you MUST provide a brief one-sentence \
explanation of the primary issue and what to fix — never leave it empty. When \
'adequate' is true, use an empty string."
}

IMPORTANT: Return ONLY the JSON object, no additional text or explanation. \
A non-empty 'critique' is REQUIRED whenever 'adequate' is false.
"""
)

REFLECTION_CONVERSATION_TEMPLATE = dedent(
    """\
Conversation History (and potential tool calls):
<conversation_history>
{conversation_history_text}
</conversation_history>
"""
)

REFLECTION_USER_PREAMBLE = "Original User Request:"

REFLECTION_ANSWER_TEMPLATE = dedent(
    """\
Agent's Answer to Evaluate:
<agent_answer>
{agent_answer}
</agent_answer>

Evaluate the answer against the original request (including any images above) \
and return ONLY the JSON object described in the instructions.
"""
)

REFINEMENT_PROMPT = dedent(
    """\
Your previous answer was flagged as inadequate. Review the critique and output \
an improved answer that resolves it.

Critique: {critique}
"""
)

# Belt-and-suspenders steer for the rare case where the judge rejects a draft
# but supplies no critique (the rubric forbids this). Without a concrete reason
# the model would regenerate the same answer, so push it to materially improve
# the response rather than waste the refinement turn.
REFINEMENT_PROMPT_NO_CRITIQUE = dedent(
    """\
Your previous answer was flagged as inadequate, but no specific reason was \
given. Re-examine it for accuracy, completeness, and whether it directly \
answers the request, then output a materially improved answer.
"""
)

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
    "REFLECTION_RUBRIC",
    "REFLECTION_CONVERSATION_TEMPLATE",
    "REFLECTION_USER_PREAMBLE",
    "REFLECTION_ANSWER_TEMPLATE",
    "REFINEMENT_PROMPT",
    "REFINEMENT_PROMPT_NO_CRITIQUE",
    "QUERY_REWRITE_PROMPT",
]
