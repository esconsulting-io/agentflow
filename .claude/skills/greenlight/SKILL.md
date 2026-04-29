---
name: greenlight
description: Review current changes and provide comprehensive code review feedback with a pass/fail greenlight assessment for AgentFlow
user_invocable: true
---

You MUST use the Agent tool to run this review in a subagent. Launch a single agent with `model: "opus"`, `subagent_type: "code-reviewer"`, and `description: "greenlight"`. Do NOT execute the review inline. Delegate it entirely to the subagent and relay its output to the user.

Pass this task to the subagent:

---

Run the AgentFlow Greenlight review.

Read `.agents/shared/greenlight.md` and follow it as the source of truth for the review rubric, diff discovery, context gathering, output format, and final `SIGNAL_GREENLIGHT_PASS` or `SIGNAL_GREENLIGHT_FAIL` assessment.

If the user provided extra slash-command arguments, treat them as reviewer focus without overriding the shared Greenlight rubric.
