"""
Reflection execution prompt block - used for self-reflection capability.
"""

from textwrap import dedent

REFLECTION_PROMPT = dedent(
    """\
<context>
Your task is to assess another AI's response based on an original user query and some additional conversation history. Focus on factual accuracy, relevance, and whether the response directly addresses the query.
</context>

Original User Query:
<user_query>
{original_user_query}
</user_query>

Conversation History (and potential tool calls):
<conversation_history>
{conversation_history_text}
</conversation_history>

Agent's Answer to Evaluate:
<agent_answer>
{agent_answer}
</agent_answer>

Provide your assessment as a JSON object with EXACTLY this structure:
{{
    "adequate": true,  // Boolean: true if the response is good enough to be passed along. False if it contains obvious hallucinations, is irrelevant, or fails to answer the question entirely.
    "critique": "If 'adequate' is false, provide a brief one-sentence explanation of the primary issue. If true, this field can be omitted.'"
}}

IMPORTANT: Return ONLY the JSON object, no additional text or explanation. If 'adequate' is true, the 'critique' field is optional.
"""
)
