"""
Memory usage prompt block - defines how to leverage memory and context.
"""

# Memory and context usage guidelines
MEMORY_USAGE = """<memory_usage>
When relevant, incorporate:
1. Project-scoped facts first.
2. User identity facts second.
3. Session events last.
If preferences conflict, use the most recent confirmed fact.
</memory_usage>"""




