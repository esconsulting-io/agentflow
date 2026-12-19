// P10 · Prompt Builder composition and preview. Owner: the P10 scene session (docs/workflows/scenes/README.md).
// This scene's contributions to shared operations: see ./registry.ts for what can be declared.
//
// P10 owns the "builder" save domain: the first step of an aggregate Save (builder → Instructions →
// Config). Its draft is the slice "builder.composition" (../prompt-builder.ts). The slice is not
// part of an agent's saved config, so `hydrate` cannot fill it: edit/P10PromptBuilder.vue loads it
// when the builder is first opened in an Edit, from its own read of the prompt.
//
//   check  Before ANY domain of a Save is sent: the prompt is read again. If it moved since the draft
//          began (another person saved it), or the read fails, the whole Save is refused and nothing is
//          written. The refusal is a SaveRefusedError whose `cause` is the PromptBuilderSaveError.
//   run    The versioned save: ordered block IDs, staged mutations, both expected revisions; then a
//          read that confirms. Instructions (P09) runs next and reads the prompt again itself, so it
//          saves on top of what this step wrote.
import { defineAgentScene } from "./registry.ts";
import { PromptBuilderSaveError, announcePromptCompositionSaved, compositionSlice, createdNotIncluded, savedComposition } from "../prompt-builder.ts";
import type { PromptBuilderRepository, PromptComposition, PromptCompositionSnapshot } from "../prompt-builder.ts";
import { confirmed, outcomeOf } from "../write-outcome.ts";

type Repository = Partial<PromptBuilderRepository>;
const draftOf = (drafts: object) => (drafts as Record<string, unknown>)[compositionSlice] as PromptComposition | undefined;

export default defineAgentScene({
  id: "P10",
  sliceLabels: { [compositionSlice]: "Prompt blocks" },
  save: [{
    domain: "builder", kind: "step",
    async check({ agentId, drafts, repository, signal }) {
      const repo = repository as unknown as Repository, draft = draftOf(drafts);
      if (!repo.checkPromptComposition || !draft) return;
      const problem = await repo.checkPromptComposition(agentId, draft, signal);
      // Thrown, not returned: the refusal then carries this typed error as its `cause`, so the page can
      // tell a builder conflict from any other refused Save without reading the message.
      if (problem) throw new PromptBuilderSaveError(problem);
    },
    async run({ agentId, drafts, repository }) {
      const repo = repository as unknown as Pick<PromptBuilderRepository, "savePromptComposition">, draft = draftOf(drafts);
      if (!draft) return { status: "rejected", error: new PromptBuilderSaveError({ kind: "unloaded", reason: "Prompt Builder’s changes couldn’t be prepared. Open Prompt Builder and try again." }) };
      const outcome = await outcomeOf(() => repo.savePromptComposition(agentId, draft));
      // Answered, and the read shows another composition: that read is the saved state the draft is now compared with.
      if (outcome.status === "unconfirmed" && outcome.observed) {
        const { snapshot } = outcome.observed as { snapshot: PromptCompositionSnapshot };
        return { ...outcome, observed: { [compositionSlice]: savedComposition(snapshot) } as never };
      }
      if (outcome.status !== "confirmed") return outcome;
      announcePromptCompositionSaved(agentId, createdNotIncluded(draft));
      return confirmed({ [compositionSlice]: savedComposition(outcome.value) } as never);
    },
  }],
});
