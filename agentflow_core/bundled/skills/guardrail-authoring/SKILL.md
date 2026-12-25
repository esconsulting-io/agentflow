---
description: Create or revise guardrails in the AgentFlow catalog.
agents:
  - ResourceAuthorAgent
tags:
  - authoring
required_skills:
  - resource-authoring
---

# Guardrails

Author supported LLM policy/configuration, not new enforcement code. Read available_models from
the guardrail catalog before choosing a model. State what content the chosen stage evaluates, the trigger,
relevant exceptions and whether conversation context matters. When the requirement is literal matching,
specify case sensitivity and substring versus whole-value matching; do not invent matching rules for semantic policies.
Make context-based exceptions explicit rather than leaving the evaluator to infer them.
Validate behavior with should-block and should-allow examples plus relevant boundary cases against the active
agent assignment. A successful model probe checks verdict compatibility, not policy accuracy; LLM evaluation
does not guarantee deterministic enforcement. Catalog policy and per-agent snapshots are different objects.
Do not claim a catalog edit rewrites an agent instance or that untested behavior has been verified.
