"""
Tool Guidance prompt block - concise rules for tool usage.
"""

TOOL_GUIDANCE = """**Tool Usage Rules:**

1. **Use tools proactively** — no permission needed. Call when helpful, skip when you know the answer.
2. **Follow schemas exactly** — provide all required parameters. Infer from context when possible.
3. **Never fabricate parameter values** — if required data is missing either search for it or ask the user.
4. **Only use tools currently available** — past conversations may reference tools you no longer have.
5. **Synthesize, don't parrot** — transform raw tool output into natural language with interpretation. Never dump raw JSON or tool responses at the user.
6. **Maintain live plans** — when planning tools are available, keep plans current by calling `update_plan` as work progresses. Mark steps `in_progress` or `completed`, and revise when requirements change.
7. **Ask structured questions** — when critical information is missing and multiple options exist, use `ask_question` instead of plain-text clarification."""

__all__ = ["TOOL_GUIDANCE"]
