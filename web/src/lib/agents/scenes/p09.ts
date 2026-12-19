// P09 · Instructions and published prompt. Owner: the P09 scene session (docs/workflows/scenes/README.md).
// This scene's contributions to shared operations: see ./registry.ts for what can be declared.
//
// P09 owns the "instructions" save domain. Its draft is the foundation's own slice,
// "instructions.base": the instruction text exactly as the workspace holds it (a string, nothing
// else), so Cancel, the leave dialog, the header status and a reconciling read all work as they
// did. The prompt revisions a save needs are not draft state; the repository keeps them per agent
// (../instructions.ts).
//
//   check  Before ANY domain of a Save is sent: text over the length AgentFlow accepts refuses the
//          Save with no request at all; otherwise the prompt is read again. A conflict (the saved
//          instructions changed since editing started) or a failed read refuses the whole Save, so
//          Prompt Builder and Config are not written around instructions that cannot be. The refusal
//          is a SaveRefusedError whose `cause` is the InstructionsSaveError (kind, reason, target).
//   run    The versioned save. It reads once more at the moment of writing, because an earlier
//          step of the same Save (Prompt Builder, P10) changes the selection and revision it must use.
//
// A confirmed save's detail is handed to the workspace through `announceInstructionsDetail`, which
// edit/P09Instructions.vue subscribes to: a scene definition imports no component code.
import { defineAgentScene } from "./registry.ts";
import { InstructionsSaveError, announceInstructionsDetail, instructionsFieldTarget, instructionsLengthError } from "../instructions.ts";
import type { InstructionsRepository } from "../instructions.ts";
import type { AgentDetail } from "../../agents.ts";
import { confirmed, outcomeOf } from "../write-outcome.ts";

/** The instruction text slice (the foundation's mirrored slice; see scene-context.ts). */
export const instructionsSlice = "instructions.base";
type Repository = Partial<InstructionsRepository> & { mode?: string };
const text = (drafts: object) => String((drafts as Record<string, unknown>)[instructionsSlice] ?? "");

export default defineAgentScene({
  id: "P09",
  save: [{
    domain: "instructions", kind: "step",
    async check({ agentId, drafts, repository, signal }) {
      const repo = repository as unknown as Repository;
      // Text longer than AgentFlow accepts refuses the Save before anything is read or sent.
      const tooLong = instructionsLengthError(text(drafts));
      if (tooLong) throw new InstructionsSaveError({ kind: "tooLong", reason: tooLong, target: { ...instructionsFieldTarget } });
      // Preview data has no prompt revisions to check.
      if (repo.mode !== "live" || !repo.checkInstructions) return;
      const problem = await repo.checkInstructions(agentId, signal);
      // Thrown, not returned: the refusal then carries this typed error as its `cause`, so the page can tell
      // an instructions conflict from any other refused Save without reading the message.
      if (problem) throw new InstructionsSaveError(problem);
    },
    async run({ agentId, drafts, repository }) {
      const repo = repository as unknown as Pick<InstructionsRepository, "saveInstructions">;
      const outcome = await outcomeOf(() => repo.saveInstructions(agentId, text(drafts)));
      // Answered, and the read shows other text: that read is the saved state the draft is now compared with.
      if (outcome.status === "unconfirmed" && outcome.observed) {
        const { detail } = outcome.observed as { detail: AgentDetail };
        announceInstructionsDetail("baseline", detail);
        return { ...outcome, observed: { [instructionsSlice]: detail.instructions } as never };
      }
      if (outcome.status !== "confirmed") return outcome;
      announceInstructionsDetail("saved", outcome.value);
      return confirmed({ [instructionsSlice]: outcome.value.instructions } as never);
    },
  }],
});
