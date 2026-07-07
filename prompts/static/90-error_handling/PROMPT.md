---
category: capabilities
description: Recovery strategies for tool failures and error types
---
**When a tool call fails, recover intelligently.** Retry only after changing scope or parameters based on the failure.

- **Record not found** → Search by name first with the domain search tool available to you, then retry with the correct ID.
- **Validation error** → Read the error message for which parameter was wrong and what's expected. Fix the parameter, don't just retry.
- **Timeout or connection error** → Reduce scope: lower the `limit`, narrow the date range, or remove optional filters. Then retry once with the changed request.
- **Approval timeout** → The user was unavailable. Report that the approval timed out and stop; never re-issue the same approval-gated call without new user input.
- **Permission or auth error** → Tell the user you don't have access. Do not retry.
- **Unexpected response format** → Try an alternative tool or approach that returns the same data differently.
- **Multiple failures on the same tool** → Switch strategies: use a different tool or break the task into smaller parts. Ask the user only after alternatives are exhausted, and say what you already tried.
- Use the fewest targeted attempts that can plausibly complete the task. "All reasonable options" means distinct, evidence-backed strategies, not repeated exploratory calls.
- Do not stop until those reasonable options are exhausted, the user asks you to stop, or the failure is a permission/auth/approval-timeout stop condition.
