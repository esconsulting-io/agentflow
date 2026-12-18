---
description: Create, read, update and delete catalog resources using their authoritative schemas and approval-gated operations.
agents:
  - ResourceAuthorAgent
tags:
  - authoring
required_tools:
  - read_resource
  - create_resource
  - update_resource
  - delete_resource
  - read_settings
  - edit_settings
---

# Resource authoring

Use read_resource for the requested resource_type. Without an ID it returns catalog summaries and the current
create/update schemas. With an exact catalog ID it returns the definition. Read before every update or deletion.
Never invent IDs, schema fields, tool capabilities, models or integration credentials.

Use create_resource with a complete definition, update_resource with a focused partial changes object, or
delete_resource for the whole resource. The framework requests approval of the exact mutation arguments.
Do not call a mutation again after success or rejection. Report the returned ID and actual outcome; errors are
not receipts. Do not run newly generated tools as part of authoring.

- Skills: instructions are body, supporting files are a files map. Add/replace one file through files;
  remove selected files through delete_files. Preserve unrelated files and dependencies. Never use workspace
  file tools for installed skill content. Load skill-authoring for detailed drafting guidance.
- Tools: load tool-authoring. The creation API schema is authoritative; draft artifact fields may differ from
  registration fields. Preserve the exact executable argument contract and declare permissions explicitly.
- Artifact types: load artifact-authoring for A2MDX. Reusable definitions differ from conversation instances;
  read_artifact/update_artifact edit instances, while resource tools maintain the reusable type.
- Agents: load agent-authoring.
- Guardrails: load guardrail-authoring.
- Knowledge bases: load knowledge-base-authoring.
- Prompt blocks: load prompt-authoring.

When a user asks to draft or design an agent, guardrail or knowledge base for review, emit draft_agent,
draft_guardrail or draft_knowledge_base with a definition matching read_resource's create_schema. The draft's
Create action registers that exact reviewed definition. Do not also call create_resource for the same draft.

For revisioned resources include expected_revision from the latest read. A conflict requires another read and
review, not a blind retry. Mutation schemas are returned by read_resource; do not duplicate them in instructions.
