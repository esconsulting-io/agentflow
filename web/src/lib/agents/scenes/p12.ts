// P12 · Existing resource assignments and recovery. Owner: the P12 scene session (docs/workflows/scenes/README.md).
// Assignments on a saved agent are immediate writes, not edit-session drafts, so this scene adds
// nothing to the aggregate Save, the create request or the Config form. It keeps the view state
// its mounts share: the pending write, the outcome notice and what has to be reconciled.
import type { ResourceSection } from "../../agents.ts";
import type { FilterSetValue } from "@esconsulting-io/acorn-ui-vue";
import { defineAgentScene } from "./registry.ts";

/** What "Try again" repeats, or what a reload has to compare the saved state with. */
export type AssignmentRetry =
  // A delta, never a complete list: it is applied to whatever is saved when it runs, so it cannot undo someone else's change.
  | { kind: "assign"; add: string[]; remove: string[] }
  | { kind: "approval"; toolId: string; name: string; enabled: boolean };
export interface AssignmentNotice {
  section: ResourceSection;
  /** rejected: nothing saved. unconfirmed: sent, saved state unknown. partial: read back, not all saved. saved: a reload showed it landed. */
  kind: "rejected" | "unconfirmed" | "partial" | "saved";
  text: string;
  retry?: AssignmentRetry;
  /** The change was held because the agent's delete is unsettled (P17). The notice goes when the delete is settled. */
  held?: boolean;
}
export interface AssignmentStore {
  /** The agent this state belongs to. */
  agentId: string | null;
  /** Incremented when the agent changes, so a result started for an earlier visit is ignored. */
  epoch: number;
  /** Counts changes started, so a read begun before a newer change cannot replace what that change showed. */
  changes: number;
  /** The section with an assignment write in flight. One at a time per agent. */
  pending: ResourceSection | null;
  /** A write was sent and what is saved is not known: nothing more is sent until a read succeeds. */
  unreconciled: boolean;
  reconciling: boolean;
  notice: AssignmentNotice | null;
  /** The last confirmed change, said where it was made until the next one starts. */
  saved: { section: ResourceSection; text: string } | null;
  /** Tools whose approval write is in flight, and the value shown for them meanwhile. */
  approvalBusy: string[];
  approvalShown: Record<string, boolean>;
  /** The assigned-rows search of each section, kept while the agent stays open. */
  queries: Partial<Record<ResourceSection, string>>;
  filters: Partial<Record<ResourceSection, FilterSetValue>>;
}
export function createAssignmentStore(): AssignmentStore {
  return { agentId: null, epoch: 0, changes: 0, pending: null, unreconciled: false, reconciling: false, notice: null, saved: null, approvalBusy: [], approvalShown: {}, queries: {}, filters: {} };
}
export function resetAssignmentStore(store: AssignmentStore, agentId: string | null) {
  Object.assign(store, createAssignmentStore(), { agentId, epoch: store.epoch + 1 });
}

export default defineAgentScene({ id: "P12" });
