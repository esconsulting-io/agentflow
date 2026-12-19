// P01 · Create workspace, identity and local selections. Owner: the P01 scene session (docs/workflows/scenes/README.md).
// This scene's contributions to shared operations: see ./registry.ts for what can be declared.

import type { AgentCreateOptions as SubAgentCreateOptions } from "../../responses/resources/agents.ts";
import { defineAgentScene } from "./registry.ts";
import { WriteRejectedError } from "../write-outcome.ts";
import { identityValid } from "../create.ts";

export default defineAgentScene({
  id: "P01",
  // Creating here writes only the agent: scope setup at a descendant scope belongs to P07, which
  // widens this once it adds the setup steps. P01 grants create at tenant scope and decides nothing
  // elsewhere, so it never overrides a denial (base) or a later scene's decision (P16 viewers).
  permissions: ({ scope }) => scope === null ? { create: true } : {},
  createPayload(values) {
    const identity = values["config.identity"], resolved = values["create.resolved"], guardrails = values["resources.guardrails"];
    if (!identity || !identityValid(identity)) throw new WriteRejectedError("Enter a name of 2–50 characters and a description of up to 500 characters.");
    if (!resolved?.model) throw new WriteRejectedError("No model is available, so this agent can’t be created.");
    if (!guardrails || guardrails.useDefaults && !resolved.guardrailIds) throw new WriteRejectedError("The tenant’s default guardrails couldn’t be loaded, so this agent can’t be created yet.");
    const label = identity.label.trim();
    const payload: Partial<SubAgentCreateOptions> = {
      name: identity.name.trim(), description: identity.description.trim(),
      ...(label ? { label } : {}), ...(identity.icon ? { icon: identity.icon } : {}), ...(identity.iconColor ? { icon_color: identity.iconColor } : {}),
      parent_ids: [...values["config.parents"] ?? []],
      llm_config: { model: resolved.model },
      ...(values["resources.tools"] !== undefined ? { tool_ids: [...values["resources.tools"]] } : {}),
      ...(values["resources.skills"] !== undefined ? { skill_ids: [...values["resources.skills"]] } : {}),
      ...(values["resources.artifacts"] !== undefined ? { artifact_type_ids: [...values["resources.artifacts"]] } : {}),
      // A hidden Knowledge Bases section sends an explicit empty list, whatever was chosen before it was hidden.
      knowledge_base_ids: resolved.knowledgeBases ? [...values["resources.knowledge-bases"] ?? []] : [],
      guardrail_ids: guardrails.useDefaults ? [...resolved.guardrailIds!] : [...guardrails.ids],
    };
    return payload;
  },
});
