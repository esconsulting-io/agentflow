// P08 · Saved detail, edit session and leaving. Owner: the P08 scene session (docs/workflows/scenes/README.md).
// P08 registers nothing in the scene registry: its edit-session work is the workspace's own Edit, Cancel,
// Save changes and leave dialog. It exports the leave dialog's decision so it can be tested on its own.
import { defineAgentScene } from "./registry.ts";

/** The part of a workspace leave guard the decision needs (`LeaveGuard` in useAgentsWorkspace.ts). */
interface GuardSummary { label: string; save?: unknown; mode?(): "uncertain" | undefined; advice?: string; /** An uncertain guard's own title and sentence for the "leave" form (added with P07). */ leave?: { title: string; advice: string } }

/**
 * What the leave dialog offers (P08). Three kinds:
 * - "save": Save changes is the main action; the copy asks to save or discard.
 * - "discard": saving cannot finish (the only changes could not be sent even after a reload, or a
 *   blocking guard has no `save`), so Discard is the main action and nothing says "Save".
 * - "leave": every blocking piece of work is a guard whose outcome is uncertain (`mode()` is
 *   "uncertain", for example a create whose answer never came) and the agent has no unsaved drafts.
 *   That work may already exist, and leaving keeps it for checking rather than dropping it, so the
 *   dialog offers Leave and Keep editing, with no Save and no discard wording.
 */
export function leaveDecision(input: { guards: readonly GuardSummary[]; stuck: boolean; target: "navigate" | "leave" | "done"; drafts?: boolean }) {
  const name = (label: string) => label.trim() || "this work";
  const sentence = (text: string) => `${text[0].toUpperCase()}${text.slice(1)}`;
  const uncertain = input.guards.filter(guard => guard.mode?.() === "uncertain");
  if (!input.drafts && input.guards.length > 0 && uncertain.length === input.guards.length) {
    const named = uncertain.map(guard => name(guard.label)).join(" and ");
    // A single guard may say in its own words what leaving leaves behind; with two or more the generated text stays.
    const own = uncertain.length === 1 ? uncertain[0].leave : undefined;
    return { kind: "leave" as const, canSave: false, primary: "leave" as const, unsavable: [] as string[], title: own?.title ?? "Leave without confirming?", advice: own?.advice ?? `${sentence(named)} may already have been created. Leave and check later, or stay.`, unconfirmed: "Your last save couldn’t be confirmed. Discard your changes or keep editing." };
  }
  const blocked = input.guards.filter(guard => !guard.save || guard.mode?.() === "uncertain"), unsavable = blocked.map(guard => name(guard.label));
  const canSave = !input.stuck && unsavable.length === 0;
  // A guard may say in its own words why its work cannot be saved (`advice`); the generated sentence then names only the others.
  // Said once each, however many guards give the same sentence.
  const advised = [...new Set(blocked.flatMap(guard => guard.advice?.trim() ? [guard.advice.trim()] : []))], named = blocked.filter(guard => !guard.advice?.trim()).map(guard => name(guard.label)).join(" and ");
  const discardConsequence = "Discarding will permanently remove your unsaved edits.";
  // Never ask to save while Save is disabled (re-check N2, N3).
  const advice = unsavable.length ? [...(named ? [`${sentence(named)} can’t be saved from here.`] : []), ...advised, discardConsequence].join(" ")
    : !canSave ? `They can’t be saved from here. ${discardConsequence}`
    : `Save these edits ${input.target === "done" ? "to finish editing" : "before leaving"}. ${discardConsequence}`;
  /** The statement when the last save is still unconfirmed. */
  const unconfirmed = `Your last save couldn’t be confirmed. ${canSave ? "Save to check it. " : ""}${discardConsequence}`;
  return { kind: canSave ? "save" as const : "discard" as const, canSave, primary: canSave ? "save" as const : "discard" as const, unsavable, title: "Unsaved changes", advice, unconfirmed };
}

export default defineAgentScene({ id: "P08" });
