// P14 · A specialist's parent agents on the saved agent's Config page. Owner: the P14 scene session.
import { computed, reactive } from "vue";
import { DeleteUnsettledError, unsettledDeleteStep } from "../../../lib/agents/delete";
import { describeParentChange, ParentSetChangedError, parentRefusal } from "../../../lib/agents/relationships";
import { outcomeOf } from "../../../lib/agents/write-outcome";
import { useAgentScene } from "../scene-context";

/**
 * What the page says about the last parent change. One at a time, so there is one owner.
 *   saved        confirmed. `undo` is the change in reverse (never a stored set: Undo is applied
 *                to the parents as they are read at that moment).
 *   rejected     refused, nothing changed; `retry` sends the same set again.
 *   not-saved    nothing was saved: answered and not applied (`retry` sends it again), or not sent
 *                because the parents had changed elsewhere (no retry: the user decides afresh).
 *   unconfirmed  sent with no confirming read. It may have been saved, so a read settles it before
 *                anything else can be sent.
 *   unread       the saved parents could not be read, so they cannot be changed yet.
 *   held         the agent's delete is unsettled (P17), so nothing is read or sent for it. No action here: the
 *                Delete agent section has the check. It goes when the delete is settled.
 */
export interface ParentNotice { kind: "saved" | "rejected" | "not-saved" | "unconfirmed" | "unread" | "held"; text: string; undo?: { add: string[]; remove: string[] }; retry?: string[]; /** How many times in a row this same change has failed. */ attempt: number; change?: string; /** The set an unconfirmed write sent. */ target?: string[]; busy: boolean }
export interface ParentState {
  /** The set the last read showed; null until one has (and always in preview mode). */
  confirmed: string[] | null;
  pending: boolean;
  /** The fresh read made when Edit begins: a complete set is only sent from a set just read. */
  read: "ready" | "loading" | "error";
  notice: ParentNotice | null;
  /** Agents Core has refused as a parent of this one, with the reason shown in the picker. */
  blocked: Record<string, string>;
  wrote: boolean;
  /** Bumped by every write and read, so an older read is ignored. */
  ticket: number;
}
export const sameIds = (a: readonly string[], b: readonly string[]) => a.length === b.length && a.every(value => b.includes(value));
/** What Cancel calls this scene's immediate saves: "Parent agents were already saved." (`scene.noteImmediateSave`). */
export const immediateSaveLabel = "Parent agents";

export function useP14Parents() {
  const scene = useAgentScene(), workspace = scene.workspace;
  const store = scene.state<Record<string, ParentState>>("p14.parents", () => reactive({}));
  function stateFor(id: string): ParentState {
    const all = store.value;
    if (!all[id]) all[id] = { confirmed: null, pending: false, read: "ready", notice: null, blocked: {}, wrote: false, ticket: 0 };
    return all[id];
  }
  const agents = computed(() => workspace.catalog.value?.agents ?? []);
  const nameOf = (id: string) => agents.value.find(agent => agent.id === id)?.name;
  /** A failure names the one parent it was about and points at the list, which shows what is saved; it does not repeat every parent. */
  const listed = "The list above shows the saved parent agents.";
  const failed = (kind: ParentNotice["kind"], text: string, change: string, previous: ParentNotice | null, retry?: string[]): ParentNotice => {
    const attempt = previous && previous.kind !== "saved" && previous.change === change ? previous.attempt + 1 : 1;
    return { kind, text: attempt > 1 ? `${text} (attempt ${attempt})` : text, change, attempt, busy: false, ...(retry ? { retry } : {}) };
  };
  /** Parents can be written now: live data, permitted, in Edit, read, with nothing in flight or unknown, and no Save changes running. */
  const writable = (current: ParentState) => current.confirmed !== null && !current.pending && current.read === "ready" && current.notice?.kind !== "unconfirmed"
    && scene.repository.value.mode === "live" && workspace.canEdit.value && workspace.editing.value
    && !workspace.inlineConfigSession.value && !workspace.busy.value;

  /**
   * Applies one change to the agent's parents, now: `compose` turns the saved set into the set to
   * send. The saved parents are read first, and the set is sent only if they are what this page
   * last read; otherwise the page shows the saved set and the user decides again. One parent write
   * at a time per agent; a change made while one is pending, or while an earlier outcome is unknown,
   * is refused.
   */
  async function save(agentId: string, compose: (saved: readonly string[]) => readonly string[]) {
    const current = stateFor(agentId), repository = scene.repository.value, before = current.confirmed;
    if (!before || !writable(current)) return;
    // The agent itself is never sent as its own parent, whatever saved state or a caller says.
    const base = before.filter(id => id !== agentId), target = [...new Set(compose(base))].filter(id => id !== agentId);
    if (sameIds(target, base) && sameIds(before, base)) return "nothing-to-change" as const;
    const previous = current.notice, what = describeParentChange(base, target, nameOf), done = describeParentChange(base, target, nameOf, true);
    const added = target.filter(id => !base.includes(id)), removed = base.filter(id => !target.includes(id));
    // The agent's delete is unsettled: it may not exist. Like every other write it is refused here, before the parents
    // are even read, with what was not done and the one next step, and with no Try again.
    if (repository.mode === "live" && repository.deleteUnsettled(agentId)) {
      current.notice = failed("held", `Couldn’t ${what}. ${unsettledDeleteStep}`, what, null);
      return;
    }
    current.pending = true;current.notice = null;current.ticket++;
    workspace.announcement.value = "Saving parent agents.";
    const settle = () => { current.pending = false; };
    const showConflict = (savedParents: readonly string[]) => {
      current.confirmed = [...savedParents];
      current.notice = failed("not-saved", `Parent agents were changed elsewhere since this page read them, so the request to ${what} wasn’t sent. The list above now shows the saved parent agents. Make your change again if it still applies.`, what, null);
    };
    const fresh = await outcomeOf(() => repository.readParents(agentId, new AbortController().signal));
    if (scene.repository.value !== repository) { settle();return; }
    if (fresh.status !== "confirmed") {
      settle();current.read = "error";
      current.notice = { kind: "unread", text: `Couldn’t read this agent’s parent agents, so the request to ${what} wasn’t sent.`, attempt: 1, busy: false };
      return;
    }
    if (!sameIds(fresh.value, before)) {
      settle();showConflict(fresh.value);
      return;
    }
    current.wrote = true;
    const outcome = await outcomeOf(() => repository.saveParents(agentId, target, fresh.value));
    // `current` is this agent's own record, so a late answer never lands on another agent's page.
    settle();
    if (scene.repository.value !== repository) return;
    if (outcome.status === "confirmed") {
      current.confirmed = outcome.value;
      current.notice = { kind: "saved", text: `${done}. Saved.`, undo: { add: removed, remove: added }, attempt: 1, busy: false };
      workspace.announcement.value = current.notice.text;
      // Cancel cannot undo this: the host's Cancel message will say parent agents were already saved.
      scene.noteImmediateSave(immediateSaveLabel);
    } else if (outcome.status === "unconfirmed" && Array.isArray(outcome.observed)) {
      current.confirmed = outcome.observed as string[];
      current.notice = failed("not-saved", `The request to ${what} was answered, but it wasn’t saved. ${listed}`, what, previous, target);
    } else if (outcome.status === "unconfirmed") {
      current.notice = { ...failed("unconfirmed", `The request to ${what} was sent but couldn’t be confirmed. It may have been saved.`, what, previous), target };
    } else if (outcome.status === "rejected" && outcome.error instanceof ParentSetChangedError) {
      showConflict(outcome.error.savedParents);
    } else {
      // Core's reason in the app's words; or the one reason every write to this agent gets while its delete is unsettled (P17).
      const reason = parentRefusal(outcome.error, nameOf, added) ?? (outcome.error instanceof DeleteUnsettledError ? outcome.error.message : null);
      // A parent Core refuses for a loop cannot be chosen again until the page is read afresh.
      if (reason && /loop/.test(reason) && added.length === 1) current.blocked[added[0]] = "Would create a loop with this agent";
      // An agent that no longer exists cannot be added however often it is tried: no Try again for that.
      const gone = reason !== null && /no longer exists\.$/.test(reason) && !/Remove it/.test(reason);
      // It cannot be chosen again either: the picker keeps it, unavailable, with that reason, until the list is read afresh.
      if (gone && added.length === 1) current.blocked[added[0]] = "No longer exists";
      // Try again is offered only where sending the same set again could be accepted. It cannot be for an agent that
      // is gone, for a loop, for an older server's explicit parent requirement, or while the agent's delete is unsettled.
      const lastParent = reason !== null && /at least one parent/.test(reason), held = outcome.error instanceof DeleteUnsettledError;
      const futile = gone || lastParent || held || (reason !== null && /loop/.test(reason));
      // What to do instead, where the refusal does not already say.
      const instead = lastParent ? " To remove it, add another parent agent first." : "";
      current.notice = held ? failed("held", `Couldn’t ${what}. ${unsettledDeleteStep}`, what, null)
        : failed("rejected", `Couldn’t ${what}. ${reason ? `${reason} ` : ""}Nothing was changed. ${listed}${instead}`, what, previous, futile ? undefined : target);
    }
  }
  function choose(agentId: string, proposed: readonly string[]) {
    const shown = (stateFor(agentId).confirmed ?? []).filter(id => id !== agentId);
    const add = proposed.filter(id => !shown.includes(id)), remove = shown.filter(id => !proposed.includes(id));
    return save(agentId, saved => [...saved.filter(id => !remove.includes(id)), ...add.filter(id => !saved.includes(id))]);
  }
  /** Reverses the change the "saved" notice is about, against the parents as they are saved now. */
  function undo(agentId: string) {
    const current = stateFor(agentId), notice = current.notice, delta = notice?.kind === "saved" ? notice.undo : undefined;
    if (!delta) return;
    return save(agentId, saved => [...saved.filter(id => !delta.remove.includes(id)), ...delta.add.filter(id => !saved.includes(id))]).then(sent => {
      // Nothing to reverse any more (the saved parents already are what Undo would make them): the line it belonged to goes.
      if (sent === "nothing-to-change" && current.notice === notice) current.notice = null;
    });
  }
  function retry(agentId: string) { const target = stateFor(agentId).notice?.retry;if (target) return save(agentId, () => target); }

  /**
   * One fresh read of the saved parents: when Edit begins, when a detail read disagrees with a set
   * this page confirmed, on Retry, and to settle a write whose outcome is unknown. A write or a
   * newer read started meanwhile wins.
   */
  async function read(agentId: string, options: { show?: boolean } = {}) {
    const current = stateFor(agentId), repository = scene.repository.value, unknown = current.notice?.kind === "unconfirmed" ? current.notice : null;
    if (current.pending || repository.mode !== "live") return;
    // The agent's delete is unsettled, so it may not exist: it is not read (the read could only fail, and its Retry
    // with it). The parents this page already has stay on show, and the section says what waits on the check.
    if (repository.deleteUnsettled(agentId)) {
      if (options.show && !unknown) current.notice = { kind: "held", text: `Parent agents can’t be changed yet. ${unsettledDeleteStep}`, attempt: 1, busy: false };
      return;
    }
    const ticket = ++current.ticket;
    if (options.show) current.read = "loading";
    if (unknown) unknown.busy = true;
    const result = await outcomeOf(() => repository.readParents(agentId, new AbortController().signal));
    if (unknown) unknown.busy = false;
    if (scene.repository.value !== repository || current.ticket !== ticket || current.pending) return;
    if (result.status !== "confirmed") {
      if (unknown && current.notice === unknown) current.notice = { ...unknown, text: `The request to ${unknown.change} still couldn’t be checked. It may have been saved.` };
      else if (options.show) { current.read = "error";current.notice = { kind: "unread", text: "Couldn’t read this agent’s parent agents, so they can’t be changed yet.", attempt: 1, busy: false }; }
      return;
    }
    // A saved line is about the set as this page left it: a read that shows another set makes it, and its Undo, out of date.
    if (current.notice?.kind === "saved" && current.confirmed && !sameIds(current.confirmed, result.value)) current.notice = null;
    current.confirmed = [...result.value];current.read = "ready";
    if (current.notice?.kind === "unread") current.notice = null;
    if (unknown && current.notice === unknown) {
      // The read is the answer: either the change is there, or it is not.
      const change = unknown.change ?? "change the parent agents", landed = unknown.target !== undefined && sameIds(unknown.target, current.confirmed);
      if (landed) scene.noteImmediateSave(immediateSaveLabel);
      current.notice = landed ? { kind: "saved", text: `The request to ${change} was saved.`, attempt: 1, busy: false }
        : { kind: "not-saved", text: `The request to ${change} wasn’t saved. ${listed}`, change, attempt: 1, busy: false };
    }
  }
  return { scene, stateFor, choose, undo, retry, read, agents, nameOf };
}
