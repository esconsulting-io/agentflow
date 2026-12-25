---
description: Create or revise agents in the AgentFlow catalog.
agents:
  - ResourceAuthorAgent
tags:
  - authoring
required_skills:
  - resource-authoring
---

# Agents

Compose configuration and existing authorized resources, not Python classes. Use exact resource IDs.
Omitted resource lists on creation use the new-agent template; explicit empty lists mean no optional selections.
Required baseline tools and resource loaders still converge; do not try removing required tools. A definition
update is not a resource assignment operation: only send fields supported by the update schema.
For an existing agent's tool/skill/artifact/KB selections or prompt composition, reuse read_settings and
edit_settings with scope="agent" and its explicit agent_id. Read the supported paths and current values first;
preserve other selections. edit_settings obtains approval and enforces dependency/revision requirements.
