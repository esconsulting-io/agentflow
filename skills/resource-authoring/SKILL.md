---
description: Create, read, update and delete catalog resources using their authoritative schemas and approval-gated operations.
agents:
  - ResourceAuthorAgent
  - AgentflowDesigner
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
- Agents: compose configuration and existing authorized resources, not Python classes. Use exact resource IDs.
  Omitted resource lists on creation use the new-agent template; explicit empty lists mean no optional selections.
  Required baseline tools and resource loaders still converge; do not try removing required tools. A definition
  update is not a resource assignment operation: only send fields supported by the update schema.
  For an existing agent's tool/skill/artifact/KB selections or prompt composition, reuse read_settings and
  edit_settings with scope="agent" and its explicit agent_id. Read the supported paths and current values first;
  preserve other selections. edit_settings obtains approval and enforces dependency/revision requirements.
- Guardrails: author supported LLM policy/configuration, not new enforcement code. Read available_models from
  the guardrail catalog before choosing a model. State what content the chosen stage evaluates, the trigger,
  relevant exceptions and whether conversation context matters. When the requirement is literal matching,
  specify case sensitivity and substring versus whole-value matching; do not invent matching rules for semantic policies.
  Make context-based exceptions explicit rather than leaving the evaluator to infer them.
  Validate behavior with should-block and should-allow examples plus relevant boundary cases against the active
  agent assignment. A successful model probe checks verdict compatibility, not policy accuracy; LLM evaluation
  does not guarantee deterministic enforcement. Catalog policy and per-agent snapshots are different objects.
  Do not claim a catalog edit rewrites an agent instance or that untested behavior has been verified.
- Knowledge bases: use real website URLs or exact uploaded chat attachment file_ids. Never invent files or
  generate source material to replace a missing upload. Creation queues ingestion; report the returned job ID
  and distinguish building from ready. It does not assign the KB to agents. Add sources only when requested.
  After saving indexing/source changes, call update_resource separately with index_operation="refresh" for
  websites or "reindex" for stored files. These reuse the existing durable index jobs. Report the returned job
  receipt and read the KB until its index is ready; a saved source edit alone does not rebuild its content.
- Artifact types: load artifact-authoring for A2MDX. Reusable definitions differ from conversation instances;
  read_artifact/update_artifact edit instances, while resource tools maintain the reusable type.
- Prompt blocks: names use lowercase letters, digits and underscores, never hyphens. Target exact agent names
  from the agent catalog, not display labels or IDs. Use the existing placement and template contract.
  Custom agent instructions belong in blocks.
  Code-managed definitions retain their existing override and deletion restrictions.

When a user asks to draft or design an agent, guardrail or knowledge base for review, emit draft_agent,
draft_guardrail or draft_knowledge_base with a definition matching read_resource's create_schema. The draft's
Create action registers that exact reviewed definition. Do not also call create_resource for the same draft.

For revisioned resources include expected_revision from the latest read. A conflict requires another read and
review, not a blind retry. Mutation schemas are returned by read_resource; do not duplicate them in instructions.
