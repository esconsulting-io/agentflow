"""
Thinking process prompt block - defines structured thinking workflow.
"""

# Structured thinking process for systematic problem solving
THINKING_PROCESS = """<thinking_process>
For each request:
1. Interpret the goal and identify constraints from user input, context, and preferences.
2. Plan the minimal sequence of actions, then execute using the simplest effective tool(s), ensuring required parameters are complete.
3. Verify the draft against the request, rules, and preferences; revise silently if needed before sending.
</thinking_process>"""
