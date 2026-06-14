"""
Prompt templates for agent capabilities.
"""

from textwrap import dedent

PLANNING_PROMPT = dedent(
    """\
<context>
You are creating a clean, sequential plan with actionable steps for the user's request.
</context>

<instructions>
Create a plan with clean, actionable steps:
- Each step should be ONE specific action or task
- Keep steps concise and actionable (1-2 sentences max)
- Use simple, direct language: "Do X", "Prepare Y", "Set up Z"
- Order steps logically from start to finish
- Do NOT include ingredients lists, equipment lists, summaries, or explanatory text
- Do NOT include timing details, tips, variations, or extra context
- Focus only on the sequence of actions to complete the task
</instructions>

<format>
You MUST respond with valid JSON in exactly this format:

{
  "plan_steps": [
    "First specific action to take",
    "Next specific action to take",
    "Continue with specific actions"
  ]
}

CRITICAL:
- plan_steps must be an array of strings
- Each step should be a clear, actionable statement
- Do not include any other fields
- Do not include summaries, ingredients, timing, or explanatory content
"""
)

REFLECTION_RUBRIC = dedent(
    """\
<context>
Your task is to assess another AI's response based on an original user request \
and some additional conversation history. Focus on factual accuracy, relevance, \
and whether the response directly addresses the request. When the original \
request includes images, judge whether the answer is faithful to what the \
images actually show.
</context>

Provide your assessment as a JSON object with EXACTLY this structure:
{
    "adequate": true,  // Boolean: true if the response is good enough to be \
passed along. False if it contains obvious hallucinations, is irrelevant, or \
fails to answer the question entirely.
    "critique": "If 'adequate' is false, provide a brief one-sentence \
explanation of the primary issue. If true, this field can be omitted.'"
}

IMPORTANT: Return ONLY the JSON object, no additional text or explanation. \
If 'adequate' is true, the 'critique' field is optional.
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
Your previous answer was flagged as inadequate. Can you review the critique \
and output an improved answer that addresses any concerns.

Critique: {critique}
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
    "PLANNING_PROMPT",
    "REFLECTION_RUBRIC",
    "REFLECTION_CONVERSATION_TEMPLATE",
    "REFLECTION_USER_PREAMBLE",
    "REFLECTION_ANSWER_TEMPLATE",
    "REFINEMENT_PROMPT",
    "QUERY_REWRITE_PROMPT",
]
