// Synthetic Core wire handlers: aggregate Save sequencing across builder, instructions and config. Owner: P15 (see docs/workflows/scenes/README.md).
// Shapes must follow the installed SDK 2.2.23 parsers; never invent a response shape.
//
// An aggregate Save needs no endpoint of its own: its three steps are the Prompt Builder's

// same route, with the `instructions` block mutation) and the agent `PATCH`. What this module adds
// is a way to tell the two prompt saves apart, and one race the core controls cannot express.
import type { WireCall, WireDomain, WireMatch } from "./types.ts";
import type { WireState } from "./state.ts";
import { instructionsBlockId, nextCatalogRevision } from "./instructions.ts";

type Mutation = { action?: string; block_id?: string };
const mutations = (call: WireCall) => Array.isArray(call.body.block_mutations) ? call.body.block_mutations as Mutation[] : [];

/** Matchers for the steps of an aggregate Save of the agent at `base` (`/api/v1/agent/{root}[/subagents/{id}]`). */
export function aggregateSaveSteps(base: string) {
  const promptSave = (call: WireCall) => call.method === "PUT" && call.path === `${base}/prompt-blocks`;
  /** The instruction text's save: the prompt save that carries the `instructions` block. */
  const text: WireMatch = call => promptSave(call) && mutations(call).some(mutation => mutation.block_id === instructionsBlockId);
  /** The Prompt Builder's save: the prompt save that does not touch the `instructions` block. */
  const builder: WireMatch = call => promptSave(call) && !mutations(call).some(mutation => mutation.block_id === instructionsBlockId);
  const config: WireMatch = call => call.method === "PATCH" && call.path === base;
  /** The read of the prompt's revisions that every prompt save's check, write and confirmation starts with. */
  const promptRead: WireMatch = call => call.method === "GET" && call.path === `${base}/prompt-blocks`;
  /** The read that confirms a Config save. */
  const configRead: WireMatch = call => call.method === "GET" && call.path === base;
  return { builder, text, config, promptRead, configRead };
}

/**
 * The saved instruction text changes as the Prompt Builder's save is applied (a builder save that
 * also rewrote the instructions block, or another person's save landing at that moment). The
 * builder's own write is accepted and its confirming read already shows the new text and the
 * block's next revision. Returns a function that says whether it has happened.
 */
export function instructionsChangeWithBuilderSave(api: { state: WireState; setBeforeRequest(fn: ((call: WireCall) => Promise<void>) | null): void }, agentId: string, base: string, body: string) {
  const { builder } = aggregateSaveSteps(base);
  let written = false, changed = false;
  api.setBeforeRequest(async call => {
    // The request after the builder's write is the first that can see what that write left behind.
    if (written && !changed) {
      const prompt = api.state.prompts.get(agentId), block = prompt?.blocks.find(item => item.id === instructionsBlockId);
      if (!prompt || !block) throw new Error("This agent has no instructions block to change.");
      block.body = body;block.revision = (block.revision ?? 0) + 1;nextCatalogRevision(prompt);
      changed = true;
    }
    if (typeof builder === "function" && builder(call)) written = true;
  });
  return () => changed;
}

export const aggregateSaveDomain: WireDomain = {
  name: "aggregate-save",
  // No endpoint of its own: the steps are answered by the instructions, prompt-builder and config domains.
  handle() { return undefined; },
};
