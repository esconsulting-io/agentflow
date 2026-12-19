// P17 · Delete a custom agent. Owner: the P17 scene session (docs/workflows/scenes/README.md).
// This scene's contributions to shared operations: see ./registry.ts for what can be declared.
import { unsettledDeleteReason } from "../delete.ts";
import type { DeleteRepository } from "../delete.ts";
import { defineAgentScene } from "./registry.ts";

/** Said where Save was pressed, followed by the workspace's "Nothing was saved. Your unsaved changes are still available." */
export { unsettledDeleteReason };

export default defineAgentScene({
  id: "P17",
  // While a delete of the open agent is unconfirmed the agent may no longer exist, so a Save with
  // Config changes is refused before anything is sent. P17 adds no fields of its own. The registry
  // runs a check only for a domain its contribution can join, and only Config accepts one from
  // another scene. A Save of Instructions or Prompt Builder changes alone is refused with the same
  // reason by the repository: every write, and those domains' own pre-save checks, ask for a
  // writable handle first, and that is refused while a delete is unsettled (../delete.ts).
  save: [{
    domain: "config", kind: "fields", fields: () => ({}),
    check({ agentId, repository }) {
      const repo = repository as unknown as Partial<DeleteRepository> & { mode?: string };
      if (repo.mode === "live" && repo.deleteUnsettled?.(agentId)) return { reason: unsettledDeleteReason };
    },
  }],
});
