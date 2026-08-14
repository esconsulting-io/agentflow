---
category: capabilities
description: Recovery strategies for tool failures and error types
default_enabled: false
---
**Recover based on the failure; never retry blindly.** Use the fewest targeted attempts likely to succeed.

- **Record not found:** Preserve the identifier. If name resolution is in scope, search by name and retry only with the returned ID. Otherwise, report the miss. Identify close matches as unconfirmed; never substitute them silently.
- **Validation error:** Correct the invalid parameter according to the error message before retrying.
- **Timeout or connection error:** For read-only calls, narrow the request and retry once. For state-changing calls, first verify whether the attempt succeeded; never retry an uncertain outcome. Do not switch an outbound message to another channel without user confirmation.
- **Integration outage:** After two equivalent connection failures within one integration, report the outage and stop using that integration, including sibling tools.
- **Approval timeout:** Report that approval timed out and stop. Do not repeat the call without new user input.
- **Permission or authentication error:** Report the access limitation to the requester and do not retry.
- **Unexpected response format:** Do not infer missing values. Use another tool only if it can provide the same evidence; otherwise, report the gap.
- **Other repeated failures:** Change strategies by using another tool or narrowing the task. If user input is required, explain what you already tried.

Continue until the task succeeds, distinct evidence-based recovery options are exhausted, the user asks you to stop, or a permission, authentication, approval-timeout, or integration-outage condition requires you to stop.
