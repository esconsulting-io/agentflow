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
You MUST respond with valid JSON matching the strict schema supplied by the tool.
Use exactly the plan_uuid, version, and original_query values provided in the request.
Each step object must have a deterministic id, content, status, and order:

{
  "plan_uuid": "the exact provided plan UUID",
  "version": 1,
  "original_query": "the exact provided original query",
  "steps": [
    {
      "id": "step_1",
      "content": "First specific action to take",
      "status": "pending",
      "order": 0
    },
    {
      "id": "step_2",
      "content": "Next specific action to take",
      "status": "pending",
      "order": 1
    }
  ]
}

CRITICAL:
- steps must be a non-empty array of objects
- Each step should be a clear, actionable statement
- Step ids must be sequential: step_1, step_2, step_3, ...
- Step orders must start at 0 and increase by 1
- Every step status must be "pending"
- Do not include any other fields
- Do not include summaries, ingredients, timing, or explanatory content
"""
)

# Injected as a per-turn system reminder (on the user message, after the prompt
# cache breakpoints) when planning is enabled for the turn. It biases the model
# toward the planning tool without forcing it, and points reuse at the existing
# plan so a follow-up updates it instead of creating a duplicate.
PLANNING_DIRECTIVE = dedent(
    """\
    For a non-trivial, multi-step request, use the `planning` tool to lay out the steps before doing the work. \
    If a plan already exists for the current task, update it with `update_plan` rather than creating a new one. \
    Skip planning for simple, single-step requests."""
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
Your previous answer was flagged as inadequate. Can you review the critique \
and output an improved answer that addresses any concerns.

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
    "PLANNING_DIRECTIVE",
    "PLANNING_PROMPT",
    "REFLECTION_RUBRIC",
    "REFLECTION_CONVERSATION_TEMPLATE",
    "REFLECTION_USER_PREAMBLE",
    "REFLECTION_ANSWER_TEMPLATE",
    "REFINEMENT_PROMPT",
    "REFINEMENT_PROMPT_NO_CRITIQUE",
    "QUERY_REWRITE_PROMPT",
]
