---
# SKILL.md — on-demand playbook template.
#
# Copy this folder to skills/<your-skill-name>/, delete this comment block,
# and replace the body below with the playbook the agent should load when
# the description matches the user's intent.
#
# The folder name is the canonical skill identifier: lowercase letters,
# digits, and single hyphens only. A numeric prefix like `10-foo` is
# stripped from the name (useful only when the filesystem sort order
# matters — most skills don't need one).
agents: [MainAgent]          # list of agent names; omit for "all agents"
description: One-line summary shown in the available_skills block so the LLM knows when to invoke load_skill for this playbook.
tags:
  - example-skill
# required_tools: [some_tool]     # every listed tool must be callable or the skill stays hidden
# required_artifacts: [report]    # every artifact type the playbook teaches; hidden unless all are assigned
# required_skills: [other-skill] # skills always included with this one (never itself); hidden unless all are available
---

# Replace Me

Tell the LLM when to load this skill, what context to gather before acting,
and what the output should look like. Plain markdown; no placeholder
substitution.

## Support Files

Add optional reference material or scripts alongside this file — bootstrap
uploads everything in the folder into ``skill_files``.
