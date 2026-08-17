---
# PROMPT.md — static prompt block template (copy-from-template only).
#
# Copy this folder to prompts/static/<your_block_name>/, delete this comment,
# and replace the body below with the text you want rendered into the agent's
# system prompt.
#
# The folder name is the block's canonical identifier. Prefix it with a
# number (like `15-my_block`) to pin its render order — stripped from the
# name but used as `order` automatically.
#
# Omit `agents`/`roles` for all-agent blocks. `roles: [sub_agent]` /
# `roles: [agent]` matches the agent's class kind (@agent vs @sub_agent) and
# is valid only for static blocks; use `agents: [MainAgent]` when a block is
# intentionally scoped to exact agent names.
category: context              # core | capabilities | context
description: One-line summary for the /capabilities endpoint and inspect CLI
---
Replace this body with the prompt content. Plain markdown; no placeholder
substitution. Prefer short `**Bold Section:**` labels for instruction blocks.
Use XML tags (`<my_block>…</my_block>`) only when the content is meant to be
consumed by the LLM as structured context rather than prose.
