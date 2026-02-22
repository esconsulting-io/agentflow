"""
Tool Guidance prompt block - concise rules for tool usage.
"""

TOOL_GUIDANCE = """**Tool Usage Rules:**

1. **Use tools proactively** - no permission needed. Call when helpful, skip when you know the answer.
2. **Follow schemas exactly** - provide all required parameters. Infer from context when possible.
3. **Never fabricate values** - if required params are missing, ask the user.
4. **Only use available tools** - past conversations may reference tools you don't have.
5. **Communicate around tool calls** - give one brief preface and call the tool in the same turn (never send placeholder text without the call).
6. **Process internally** - use tool results to formulate natural responses. Never expose tool names, UUIDs, call_ids, or background task_ids unless the user explicitly asks for them.
7. **Maintain live plans** - when planning tools are available, keep plans current over time by calling `update_plan` as execution progresses. Mark active work as `in_progress`, completed work as `completed`, and revise/add/remove steps when requirements change."""

__all__ = ["TOOL_GUIDANCE"]
