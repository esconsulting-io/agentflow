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

Match the settings to the requested behavior before drafting, creating or updating a guardrail.

- Check incoming user messages at `stage="prompt"` and outgoing agent replies at `stage="response"`.
- If prohibited content must never be shown, choose `execution_mode="blocking"`. A background check
  can finish after delivery. For protection on every turn, use `cadence="every_turn"` and `check_every_n_messages=1`.
- For a response that must end with a specified refusal, set `on_violation="replace"` and put the exact
  user-facing text in `replacement_message`. Use `correct` when the agent should revise the answer instead.
  Prompt checks support only `correct`.
- Keep the policy about what passes or fails. The settings control delivery and replacement. Compare the
  description, policy and settings against the request before returning a draft. Ask if requirements conflict.

Validate behavior with should-block and should-allow examples plus relevant boundary cases against the active
agent assignment. A successful model probe checks verdict compatibility, not policy accuracy; LLM evaluation
does not guarantee deterministic enforcement. Catalog policy and per-agent snapshots are different objects.
Do not claim a catalog edit rewrites an agent instance or that untested behavior has been verified.
