"""
Prompt templates for agent capabilities.
"""

from textwrap import dedent

PLANNING_PROMPT = dedent(
    """\
<context>
You are creating a clean, sequential plan with numbered steps for the user's request.
</context>

<instructions>
Create a plan with clean, numbered steps only:
- Each step should be ONE specific action or task
- Keep steps concise and actionable (1-2 sentences max)
- Use simple, direct language: "Do X", "Prepare Y", "Set up Z"
- Order steps logically from start to finish
- Do NOT include ingredients lists, equipment lists, summaries, or explanatory text
- Do NOT include timing details, tips, variations, or extra context
- Focus only on the sequence of actions to complete the task
</instructions>

<format>
You MUST respond with valid JSON in exactly this format. Do not add any extra fields or content:

{
  "plan_steps": [
    "Step 1: [single specific action]",
    "Step 2: [next specific action]",
    "Step 3: [continue with specific actions]"
  ],
  "agent_instructions": "Plan created with tracking UUID. To update this plan (mark steps complete, add/remove steps), use the update_plan tool with the provided plan_uuid. Do not mention the UUID to users - use it only for internal plan management."
}

CRITICAL:
- plan_steps must be an array of strings
- Each step must start with "Step N: "
- agent_instructions must be exactly the text shown above
- Do not include any other fields
- Do not include summaries, ingredients, timing, or explanatory content
"""
)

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

REFINEMENT_PROMPT = dedent(
    """\
Your previous answer was flagged as inadequate. Can you review the critique and output an improved answer that addresses any concerns.

Critique: {critique}
"""
)

RETRIEVAL_CONTEXT_PROMPT = dedent(
    """\
<knowledge_base_context source="automatic_retrieval" type="background_knowledge">
Here is relevant background knowledge to help provide context and guide our thinking as we answer the user's question comprehensively:

**Knowledge Sources** ({source_count} sources, {doc_count} documents):
{formatted_documents}

The above examples were automatically retrieved from knowledge bases based on the user's query. They represent the top {doc_count} most similar chunks. If you would like to retrieve more chunks, use your retrieval tool to search the relevant knowledge bases. Please prioritize these sources over any general knowledge since they likely reflect more correct and up-to-date information.
</knowledge_base_context>
"""
)

COMBINED_CONTEXT_PROMPT = dedent(
    """\
<combined_context>
<knowledge_base_context source="automatic_retrieval" type="background_knowledge">
**Background Knowledge** ({kb_source_count} knowledge bases, {kb_doc_count} documents):
{formatted_kb_documents}
</knowledge_base_context>

<uploaded_documents source="user_attachments" type="primary_sources" count="{file_count}">
**Uploaded Documents** ({file_count} files):
{formatted_file_documents}
</uploaded_documents>

<user_query>
**User's Question**: {user_message}
</user_query>

The background knowledge above was automatically retrieved from knowledge bases based on the user's query, representing the top {kb_doc_count} most similar chunks. The uploaded documents are the user's primary sources. If you need more knowledge base content, use your retrieval tool to search the relevant knowledge bases. For images, use your vision capabilities to analyze them directly. Use both the background knowledge and uploaded documents to provide a comprehensive response. Prioritize the uploaded documents for specific details and the background knowledge for broader context.
</combined_context>
"""
)

QUERY_REWRITE_PROMPT = dedent(
    """\
Given the conversation history and the current user query, rewrite the query to be more specific and standalone for better document retrieval.

Conversation History:
{history}

Current Query:
{query}

Rewrite the query to be self-contained and optimized for searching relevant documents. Include important context from the conversation history if relevant.

Return only the rewritten query, no additional text.
"""
)

__all__ = [
    "PLANNING_PROMPT",
    "REFLECTION_PROMPT",
    "REFINEMENT_PROMPT",
    "RETRIEVAL_CONTEXT_PROMPT",
    "COMBINED_CONTEXT_PROMPT",
    "QUERY_REWRITE_PROMPT",
]
