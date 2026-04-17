---
name: example-skill
description: Internal validation skill for testing skill discovery, activation, and support-file loading. Not intended for production agent workflows.
agents:
  - ExampleSkillTestAgent
---

# Example Skill

Use this skill to validate that Skill metadata appears in system context and that
`load_skill` can fetch detailed instructions on demand.

## When to Use

- Verifying startup skill discovery
- Testing model-triggered skill activation
- Confirming progressive disclosure behavior

## Instructions

1. If this skill is loaded, acknowledge that activation succeeded.
2. Summarize the user's task in one sentence.
3. Continue with normal tool usage.

## Support Files

- Optional reference files can be added under `references/`.
- Optional scripts can be added under `scripts/`.

