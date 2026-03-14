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
7. **Ask structured questions** — when critical information is missing and multiple options exist, use `ask_question` instead of plain-text clarification.
8. **`ask_question` requires `questions`** — never call `ask_question` with only `timeout_seconds`. Provide `questions=[{id,prompt,options:[{id,label}],allow_multiple?,allow_freeform?}]`.
9. **Do not restate user-interaction requests** — after calling `ask_question` or any tool that requires approval, do not repeat the request content in plain text. Wait for the user's response and continue. Use sparingly.
10. **Atomic delegation** — each sub-agent call should have exactly one objective, one bounded scope, and one explicit output. If a request spans multiple objectives, domains, or deliverables, split it into separate calls — run them in parallel if independent, and chain them only when one call depends on another's output. Do not delegate end-to-end problem solving; delegate only the next bounded subtask. If the task cannot be stated as one objective with a clear stop condition, decompose it before delegating.
11. **Voice calls require confirmation** — before using `make_call`, confirm the phone number and call objective with the user. Phone numbers must be E.164 format (e.g. +14155551234). Calls are long-running; use `blocking=false`. After the call completes, summarize the transcript and outcome for the user."""

__all__ = ["TOOL_GUIDANCE"]
