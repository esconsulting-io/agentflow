// Agent repository domain: aggregate Save across builder, instructions and config. Owner: P15 (see docs/workflows/scenes/README.md).
// The order itself is foundation-owned and lives in ./scenes/operations.ts; this module is P15's
// place for what else an aggregate Save needs: which domains a Save is about to send, what a failed
// step's error proves, and how Cancel names what a Save already wrote. Framework-free.
import { aggregateSaveOrder } from "./scenes/operations.ts";
import { InstructionsSaveError } from "./instructions.ts";
import { compositionSlice } from "./prompt-builder.ts";
import { instructionsSlice } from "./scenes/p09.ts";
import { SaveRefusedError } from "./scenes/registry.ts";

export { aggregateSaveOrder };

/** What a Save set out to do, for its message: the domains it was about to send, in order, and the section in view. */
export interface SaveAttempt { due?: readonly string[]; section?: string }

/**
 * The save domains a Save is about to send, in the aggregate order (builder, Instructions, Config).
 * A section Save sends only its own: "instructions" is the builder and the text, "config" is Config.
 */
export function dueDomains(section: "config" | "instructions" | "all", dirty: { config: boolean; instructions: boolean; anyDirty(slices: readonly string[]): boolean }): string[] {
  const unsaved: Record<string, boolean> = {
    builder: section !== "config" && dirty.anyDirty([compositionSlice]),
    instructions: section !== "config" && (dirty.instructions || dirty.anyDirty([instructionsSlice])),
    config: section !== "instructions" && dirty.config,
  };
  return aggregateSaveOrder.filter(domain => unsaved[domain]);
}

/** The draft slices of the two prompt domains, so the host can ask whether one still has an unsaved change. */
export const domainSlices: Record<string, readonly string[]> = { builder: [compositionSlice], instructions: [instructionsSlice] };

/** The HTTP status of the answer behind a write error, looking through the typed errors a save step wraps it in. */
export function refusalStatus(error: unknown): number | undefined {
  for (let current = error, depth = 0; typeof current === "object" && current !== null && depth < 5; current = (current as { cause?: unknown }).cause, depth++) {
    const code = (current as { status_code?: unknown }).status_code;
    if (typeof code === "number") return code;
  }
  return undefined;
}
/** True when the server refused a write for access (403): the agent was editable when Edit began, and is not now. */
export const accessDenied = (error: unknown) => refusalStatus(error) === 403;
/** True when a write was refused because the saved instructions changed under an unsaved text draft. */
export const instructionsConflict = (error: unknown) => error instanceof InstructionsSaveError && error.kind === "conflict";

/** True when a Save stopped for that conflict, whether its step found it or P09's pre-save check refused the whole Save for it. */
export const conflictFound = (error: unknown) => instructionsConflict(error) || error instanceof SaveRefusedError && instructionsConflict(error.cause);

/** What Cancel calls each save domain a Save has already written: plural noun phrases, as `scene.noteImmediateSave` takes. */
// The same names the save alerts use (Prompt Builder, Instructions, Config), as plural phrases.
const savedDomainLabels: Record<string, string> = { builder: "Prompt Builder changes", instructions: "Instructions", config: "Config changes" };
/** The labels of already-saved domains, in the aggregate order, for Cancel's message ("<labels> were already saved."). */
export function savedLabels(domains: readonly string[]): string[] {
  return aggregateSaveOrder.filter(domain => domains.includes(domain)).map(domain => savedDomainLabels[domain]);
}

/**
 * Whether a fully confirmed Save ends Edit (rows config.agents.edit.save-done and save-tab).
 * Only the header's Save changes does, and only when nothing is left unsaved and no leave guard is
 * holding work for this Edit (a guard that blocks "done"): that work is not this Save's to drop.
 * A section Save stays in Edit, and the leave dialog's Save goes on to its destination.
 */
export function saveEndsEdit(input: { from: "header" | "section" | "dialog"; unsaved: boolean; heldForEdit: boolean }): boolean {
  return input.from === "header" && !input.unsaved && !input.heldForEdit;
}
