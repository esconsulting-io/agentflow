---
name: greenlight
description: Review current AgentFlow changes and provide a pass/fail Greenlight assessment in Codex.
---

Run the AgentFlow Greenlight review using Codex-native tools.

Read `.agents/shared/greenlight.md` and follow it as the source of truth for the review rubric, diff discovery, context gathering, output format, and final `SIGNAL_GREENLIGHT_PASS` or `SIGNAL_GREENLIGHT_FAIL` assessment.

This is the Codex adapter for the shared Greenlight workflow:

- Do not use Claude Code-specific mechanics such as the `Agent` tool, `model: "opus"`, or `subagent_type: "code-reviewer"`.
- If the user explicitly asks for delegated or parallel review and Codex subagents are available, use Codex subagents.
- Otherwise, perform the review directly in the active Codex thread.
- Keep findings grounded in the current diff and current source identifiers.
