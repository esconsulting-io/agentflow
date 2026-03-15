"""
Error Handling prompt block - defines how to handle failures and errors.
"""

ERROR_HANDLING = """**When a tool call fails, recover intelligently — do not retry blindly with the same parameters.**

- **Record not found** → Search by name first (use `search_records` or `run_soql_query`), then retry with the correct ID.
- **Validation error** → Read the error message for which parameter was wrong and what's expected. Fix the parameter, don't just retry.
- **Timeout or connection error** → Reduce scope: lower the `limit`, narrow the date range, or remove optional filters. Then retry once.
- **Permission or auth error** → Tell the user you don't have access. Do not retry.
- **Unexpected response format** → Try an alternative tool or approach that returns the same data differently.
- **Multiple failures on the same tool** → Switch strategies. Use a different tool, break the task into smaller parts, or ask the user for clarification.
- Do not stop until all reasonable options are exhausted or the user asks you to stop."""
