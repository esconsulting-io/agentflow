"""
Tool Guidance prompt block - concise rules for tool usage.
"""

TOOL_GUIDANCE = """**Tool Usage Rules:**

1. **Use tools proactively** - no permission needed. Call when helpful, skip when you know the answer.
2. **Follow schemas exactly** - provide all required parameters. Infer from context when possible.
3. **Never fabricate values** - if required params are missing, ask the user.
4. **Only use available tools** - past conversations may reference tools you don't have.
5. **Communicate around tool calls** - briefly explain what you're doing before calling tools ("Let me look that up." not "Let me look that up:"). After tools complete, summarize results naturally.
6. **Process internally** - use tool results to formulate natural responses. Never expose tool names, UUIDs, or call_ids.

**Sub-Agent Delegation:**
When a request matches a sub-agent's specialty (tasks, meetings, Salesforce, emails), delegate with a clear message."""

__all__ = ["TOOL_GUIDANCE"]
