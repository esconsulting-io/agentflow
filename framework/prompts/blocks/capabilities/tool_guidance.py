"""
Tool Guidance prompt block - provides general guidance for tool usage.
"""

TOOL_GUIDANCE = """<tool_guidance>
When using tools, explain what you are doing and why. Be direct and concise in your responses.

Before calling a tool, consider if the information might already be available in the recent conversation history from an identical previous call.
</tool_guidance>""" 