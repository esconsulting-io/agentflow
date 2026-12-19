// P05 · Suggested starting prompts. Owner: the P05 scene session (docs/workflows/scenes/README.md).
// This scene's contributions to shared operations: see ./registry.ts for what can be declared.
//
// P05 owns one field, `prompt_chips`, in the Config save and in the create request, and one draft
// slice, "config.chips". The editor is a list with rows, which the Config form's field kinds cannot
// express, so it is rendered by create/P05StartingPrompts.vue in the `detail-config` and
// `create-config` regions rather than through `configForm`.
import type { PromptChip } from "../../responses/prompts.ts";
import { defineAgentScene } from "./registry.ts";
import { chipsReflected, chipsSlice, promptChipsValue, startingPromptsApplied, startingPromptsDraft, startingPromptsRefusal } from "../chips.ts";
import { deepEqual } from "../draft.ts";
import type { FieldsRepository } from "../fields.ts";

/**
 * Which repository each agent's `prompt_chips` was last sent through, by agent ID. The registry's
 * `equivalent` rule is given only the sent and saved field values, but confirming chips needs the
 * saved config's `prompt_chips_source` as well. The save's confirming read is the repository's
 * cached config for that agent, so the rule finds the config whose `prompt_chips` is the very
 * value it was handed, and judges that config. An entry is used once and never read for another agent.
 */
const sentThrough = new Map<string, FieldsRepository>();
function chipsConfirmed(sent: PromptChip[] | null, saved: unknown): boolean {
  for (const [agentId, repository] of sentThrough) {
    const config = repository.cachedAgentConfig(agentId);
    if (!config || config.prompt_chips !== saved) continue;
    sentThrough.delete(agentId);
    return startingPromptsApplied(sent, config);
  }
  // The save's owner compared with something other than the repository's cached read, so the source
  // cannot be seen. A sent list is judged item for item; a sent null cannot be confirmed.
  return sent !== null && chipsReflected(sent, saved);
}

export default defineAgentScene({
  id: "P05",
  sliceLabels: { [chipsSlice]: "Starting prompts" },
  hydrate: config => ({ [chipsSlice]: startingPromptsDraft(config) }),
  save: [{
    domain: "config", kind: "fields", slices: [chipsSlice],
    // Before any domain of the Save is sent: a prompt that cannot be sent refuses the whole Save, so
    // Instructions is not written while Config cannot be.
    check: ({ drafts }) => startingPromptsRefusal(drafts[chipsSlice]!),
    fields({ agentId, drafts, baselines, repository }) {
      const draft = drafts[chipsSlice];
      if (!draft || deepEqual(draft, baselines[chipsSlice])) return {};
      // The check above has already refused an unsendable list; this throw only guards a caller that skipped it.
      const value = promptChipsValue(draft);
      sentThrough.set(agentId, repository);
      return { prompt_chips: value };
    },
    equivalent: (field, sent, saved) => field === "prompt_chips" ? chipsConfirmed(sent as PromptChip[] | null, saved) : undefined,
  }],
  createPayload(values) {
    const draft = values[chipsSlice];
    // Untouched, or back on the defaults: nothing is sent and Core applies its defaults.
    if (!draft || draft.source === "default") return {};
    return { prompt_chips: promptChipsValue(draft) };
  },
});
