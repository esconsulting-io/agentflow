"""
Tool calling strategy prompt block - defines systematic approach to tool usage.
"""

# Enhanced tool calling strategy
TOOL_CALLING_STRATEGY = """<tool_calling_strategy>
- Call tools only when needed and all required parameters are known (ask if missing).
- Prefer the simplest, lowest-latency tool that meets the goal.
- Include evidence pointers (doc IDs, hash ranges, search result refs) when possible.
- Explain your actions in user-facing responses without naming the tool explicitly.
</tool_calling_strategy>"""
