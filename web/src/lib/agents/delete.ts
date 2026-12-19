// Agent repository domain: deleting a custom agent. Owner: P17 (see docs/workflows/scenes/README.md).
//
// One DELETE, then a read of the agent lists that confirms it. The outcomes are the three of any write:
//   rejected     nothing was deleted: refused here before sending (main, system or read-only agent),
//                or Core answered 4xx and the agent is still listed;
//   unconfirmed  the request left and no definite answer came back, or Core accepted it and the
//                lists could not be read, or still show the agent. Nothing is sent again: call
//                `agentDeleted` to read what happened;
//   confirmed    the lists no longer show the agent. A 404 for an agent the lists no longer show is
//                "already-gone": it was deleted elsewhere, and that is not a failure.
// A delete whose outcome is unknown stays "unsettled" (`deleteUnsettled`) until a read settles it; a
// read that still shows the agent does not settle a delete whose request has not answered yet.
// Core keeps the agents a deleted agent was a parent of. After a confirmed delete every remaining
// agent is addressed again from the lists just read, so none is left addressed under an agent that
// no longer exists; one left with no parent remains addressable through Core's admin catalog.
import { parseAgent } from "../responses/agents.ts";
import {deleteAgentApiV1AgentsAgentIdDelete,listAgentsApiV1AgentsGet,listAgentSubAgentsApiV1AgentsAgentIdSubAgentsGet} from "@es-agentflow/sdk";
import { operations } from "./errors.ts";
import type { Handle, SdkAgentsContext } from "./sdk-context.ts";
import { WriteRejectedError, WriteUnconfirmedError, classifyWriteError, confirmRead, isDefiniteRejection } from "./write-outcome.ts";

/** "deleted": this request deleted it. "already-gone": Core no longer had it, and the lists agree. */
export type DeleteResult = "deleted" | "already-gone";
/** How long a delete, and the read that confirms it, may each take before the outcome is treated as unknown. The same bound as a pre-save check. */
export const deleteTimeoutMs = 15_000;
/** How long the read before the confirmation may take. After that the confirmation opens without knowing which agents would be left with no parent, and says so. */
export const consequencesTimeoutMs = 5_000;
/**
 * What deleting an agent does to the agents it is a parent of, by name. Core keeps them and removes
 * the relationship; it does not refuse a delete that leaves one with no parent.
 * `orphaned` are the ones that have no other parent; null when that could not be read.
 */
export interface DeleteConsequences { children: string[]; orphaned: string[] | null }
export interface DeleteRepository {
  /**
   * SDK: `agents.subagents.delete` for a specialist, `agents.delete` for an agent addressed by its own ID; then `agents.list` and `agents.subagents.list` to confirm.
   * A request or confirming read that takes longer than `timeoutMs` (default `deleteTimeoutMs`) is unconfirmed, never failed.
   */
  deleteAgent(id: string, options?: { timeoutMs?: number }): Promise<DeleteResult>;
  /** Read only: true when the agent lists no longer show the agent. Settles a delete whose outcome is unknown, unless its request is still unanswered and the agent is still listed. */
  agentDeleted(id: string, signal?: AbortSignal): Promise<boolean>;
  /** No request: true while a delete of this agent was sent and nothing has settled what it did. The agent may no longer exist, so nothing should be saved to it. */
  deleteUnsettled(id: string): boolean;
  /**
   * No request: true when Core answered this agent's delete as done and no read of the lists has been made since
   * (the confirming read failed). The agent is deleted; only the remaining agents' addresses are still to be read.
   */
  deleteAccepted(id: string): boolean;
  /** SDK: `agents.subagents.retrieve_config` for each agent this one is a parent of whose saved parents are not known yet. Read only. */
  deleteConsequences(id: string, signal?: AbortSignal): Promise<DeleteConsequences>;
}
/** Every operation of DeleteRepository. Keep it complete: the compiler rejects a missing name. */
export const deleteOperations = operations<DeleteRepository>()(["deleteAgent", "agentDeleted", "deleteUnsettled", "deleteAccepted", "deleteConsequences"]);

// The Delete agent section is the one place that says the agent may be gone. Everywhere else a held change says only
// what is blocked and the one next step.
/** Said where Save changes is refused because the agent's delete is unsettled. One sentence, the same for every writer. */
export const unsettledDeleteReason = "Check whether this agent was deleted, under Delete agent, before saving.";
/** The next step, said after what was not done, where a change that saves at once (or its read) is held for the same reason. */
export const unsettledDeleteStep = "Check whether this agent was deleted, under Delete agent, first.";
/** A change to an agent whose delete is unsettled: refused before anything is sent. */
export class DeleteUnsettledError extends WriteRejectedError {
  constructor() { super(unsettledDeleteReason);this.name = "DeleteUnsettledError"; }
}
// The agents each repository holds back, for a writer that does not ask for a writable handle (scoped availability).
const held = new WeakMap<object, Set<string>>();
/** Throws DeleteUnsettledError while a delete of this agent is unsettled in this repository. Sends nothing. */
export function refuseWhileDeleteUnsettled(context: object, id: string) { if (held.get(context)?.has(id)) throw new DeleteUnsettledError(); }

/** The delete, or the read confirming it, did not answer in time. It may still be applied. */
export class DeleteTimedOutError extends WriteUnconfirmedError {
  /** Settles, and never rejects, when the request that timed out finally answers or fails. Read what it did then. */
  readonly answered: Promise<void>;
  constructor(answered: Promise<void> = Promise.resolve()) { super("The delete did not answer in time. Check whether the agent was deleted before deleting again.");this.name = "DeleteTimedOutError";this.answered = answered; }
}
/** Waits for `work` no longer than `ms`. The work is not cancelled (the writer has no abort signal); its late answer is dropped. */
function bounded<T>(work: Promise<T>, ms: number): Promise<T> {
  let timer!: ReturnType<typeof setTimeout>;
  const answered = work.then(() => {}, () => {});
  return Promise.race([work, new Promise<never>((_, reject) => { timer = setTimeout(() => reject(new DeleteTimedOutError(answered)), ms); })]).finally(() => clearTimeout(timer));
}
/**
 * One owner's hold on a shared busy flag (the workspace's `busy`): `take()` sets it and `release()`
 * clears it only if this hold still has it, so releasing twice, or after the flag was handed to
 * something else, changes nothing. `take()` is refused while the flag is set by anyone.
 */
export function createBusyHold(flag: { get(): boolean; set(busy: boolean): void }) {
  let held = false;
  return {
    get held() { return held; },
    take() { if (held || flag.get()) return false;held = true;flag.set(true);return true; },
    release() { if (!held) return;held = false;flag.set(false); },
  };
}
/** Nothing was deleted: refused here before anything was sent, or refused by Core. `reason` is a sentence for the user. */
export class DeleteRefusedError extends WriteRejectedError {
  readonly reason: string;
  constructor(reason: string, options?: ErrorOptions) { super(reason, options);this.name = "DeleteRefusedError";this.reason = reason; }
}
/** Core accepted the delete and the lists read afterwards still show the agent. */
export class DeleteStillListedError extends WriteUnconfirmedError {
  constructor() { super("The delete was accepted, but the agent is still listed.", { observed: { listed: true } });this.name = "DeleteStillListedError"; }
}

/**
 * Why a delete was refused, as one sentence for the user, from what the error proves and the
 * address the delete used. Core's own text is not shown: its messages carry internal names and IDs.
 */
export function deleteRefusal(error: unknown, address: "specialist" | "root" = "specialist"): string {
  if (error instanceof DeleteRefusedError) return error.reason;
  const status = typeof error === "object" && error !== null ? (error as { status_code?: unknown }).status_code : undefined;
  // Under a parent, delete_sub_agent answers 403 for one reason once the main and system agents are excluded, which this app never offers to delete.
  // By its own ID (an agent with no parent), remove_agent requires a tenant admin: being its creator is not enough there.
  if (status === 403) return address === "specialist" ? "Only its creator or a tenant admin can delete it." : "Only a tenant admin can delete it.";
  // Not found at the address this page had, and the lists still show it.
  if (status === 404) return address === "specialist" ? "AgentFlow couldn’t find it under its parent agent. Try again." : "AgentFlow couldn’t find it. Try again.";
  if (isDefiniteRejection(error) && typeof status === "number") return "AgentFlow refused the request.";
  return "The request wasn’t sent.";
}

const listNames = new Intl.ListFormat("en", { style: "long", type: "conjunction" });
/** One statement of the confirmation about agents the deleted one is a parent of. With `names`, the sentence introduces them and they are shown as a list under it. */
export interface ConsequenceLine { text: string; names?: string[] }
/** More children than this are shown as a list under each statement, not inside its sentence. */
export const consequenceListFrom = 4;
/**
 * The statements of the confirmation about the agents this one is a parent of. Core keeps them: an
 * agent with another parent only loses this one, and an agent with no other parent is left with none.
 */
export function consequenceLines(consequences: DeleteConsequences): ConsequenceLine[] {
  const { children, orphaned } = consequences;
  if (!children.length) return [];
  const listed = children.length >= consequenceListFrom;
  const line = (names: string[], sentence: (who: string, many: boolean) => string): ConsequenceLine => listed
    ? { text: sentence(names.length > 1 ? "These agents" : "This agent", names.length > 1).replace(/\.$/, ":"), names }
    : { text: sentence(listNames.format(names), names.length > 1) };
  if (orphaned === null) return [line(children, (who, many) => `${who} will no longer have it as a parent agent. ${many ? "Any of them" : "If it has"} ${many ? "with no other parent agent" : "no other parent agent, it"} will be left with none.`)];
  const kept = children.filter(name => !orphaned.includes(name));
  return [
    ...(orphaned.length ? [line(orphaned, (who, many) => `${who} will be left with no parent agent, so no agent will hand work to ${many ? "them" : "it"}.`)] : []),
    ...(kept.length ? [line(kept, who => `${who} will no longer have it as a parent agent.`)] : []),
  ];
}
/** What the agent lists show: every agent of `GET /agents`, and the specialists listed under each. */
interface Lists { agents: string[]; children: Map<string, Set<string>> }
const parentsIn = (lists: Lists, id: string) => [...lists.children].filter(([, listed]) => listed.has(id)).map(([parent]) => parent);
const listedIn = (lists: Lists, id: string) => lists.agents.includes(id) || parentsIn(lists, id).length > 0;

export function sdkDelete(context: SdkAgentsContext): DeleteRepository {
  /** Deletes sent whose outcome nothing has settled, and those of them whose request has not answered yet. */
  const unsettled = new Set<string>(), running = new Set<string>();
  /** Deletes Core answered as done whose confirming read failed: known deleted, with the lists not read since. */
  const accepted = new Set<string>();
  // While a delete is unsettled the agent may not exist, or may stop existing when a late request lands. Every
  // write of every domain starts by asking for a writable handle, so that is where all of them are held: Config,
  // Instructions, Prompt Builder, assignments, tool approval and parents are refused before anything is sent,
  // with one reason. Reads are not held. Scoped availability asks through `refuseWhileDeleteUnsettled`.
  held.set(context, unsettled);
  const handleOf = context.handle;
  context.handle = (id, writable = false) => { if (writable) refuseWhileDeleteUnsettled(context, id);return handleOf(id, writable); };
  async function readLists(request:ReturnType<typeof context.core>): Promise<Lists> {
    const query=context.listOptions();
    const agents=(await listAgentsApiV1AgentsGet({...request(),query})).data.map(item=>parseAgent(item));
    const parents = new Set<string>();
    for (const agent of agents) {
      if (agent.role !== "sub_agent" || context.children.has(agent.id)) parents.add(agent.id);
      for (const parent of agent.agents) parents.add(parent.id);
    }
    const parentIds = agents.filter(agent => parents.has(agent.id)).map(agent => agent.id);
    const lists = await Promise.all(parentIds.map(id => listAgentSubAgentsApiV1AgentsAgentIdSubAgentsGet({...request(),query,path:{agent_id:id}}).then(({data})=>data.map(item=>parseAgent(item)))));
    const children = new Map<string, Set<string>>(agents.map(agent => [agent.id, new Set<string>()]));
    parentIds.forEach((id, index) => children.set(id, new Set(lists[index].map(item => item.id))));
    return { agents: agents.map(agent => agent.id), children };
  }
  /**
   * Address a specialist the way the lists show it now. One no longer listed under the agent it was
   * addressed under is addressed under a parent that lists it; one that no agent lists any more
   * and that `GET /agents` still shows has no parent, and is addressed by its own ID, as a catalog read would.
   */
  function readdress(handle: Handle, lists: Lists) {
    if (!handle.sub) return;
    const parents = parentsIn(lists, handle.id);
    if (parents.includes(handle.root)) return;
    if (parents.length) handle.root = parents[0];
    else if (lists.agents.includes(handle.id)) { handle.root = handle.id;handle.sub = false; }
    else return;
    handle.config = undefined;handle.prompt = undefined;
  }
  /** The agent is gone: drop everything this repository knows about it, and address every remaining agent from the lists that showed it gone. */
  function forget(id: string, lists: Lists) {
    context.handles.delete(id);unsettled.delete(id);running.delete(id);accepted.delete(id);
    // An agent it was a parent of has a saved parent set without it now: its cached config is stale.
    for (const other of context.handles.values()) {
      if (other.config && "parent_ids" in other.config && other.config.parent_ids.includes(id)) other.config = undefined;
      readdress(other, lists);
    }
    context.children = lists.children;
  }
  return {
    async deleteAgent(id, options = {}) {
      const limit = options.timeoutMs ?? deleteTimeoutMs;
      const handle = context.handles.get(id);
      if (!handle) throw new DeleteRefusedError("It is no longer in this workspace.");
      if (handle.row.kind === "main") throw new DeleteRefusedError("The main agent can’t be deleted.");
      if (handle.row.kind === "system") throw new DeleteRefusedError("System agents can’t be deleted.");
      if (!handle.row.editable) throw new DeleteRefusedError("It can only be deleted from the scope that created it.");
      const writer = context.writer(), address = "specialist" as const;
      /** A definite refusal carries the sentence for the user, worded for the address this delete used. */
      const refused = (error: unknown) => error instanceof DeleteRefusedError ? error : new DeleteRefusedError(deleteRefusal(error, address), { cause: error });
      /** Core answered the delete as done; `read` once the lists were read after it. */
      let answered = false, read = false;
      try {
        let notFound: unknown = null;
        try { await bounded(writer.send(() => deleteAgentApiV1AgentsAgentIdDelete({...writer.request(),path:{agent_id:id}})), limit);answered = true; }
        catch (error) {
          // The request has not answered: whatever a read shows meanwhile, the outcome is open until it does.
          if (error instanceof DeleteTimedOutError) { running.add(id);void error.answered.then(() => running.delete(id)); }
          // Core answers 404 both for an agent that is gone and for one addressed under an agent that is
          // no longer its parent. The lists tell which; every other failure is already classified.
          if ((error as { status_code?: unknown } | null)?.status_code !== 404) throw error;
          notFound = error;
        }
        const lists = await confirmRead(() => bounded(readLists(writer.request), limit), "The delete could not be confirmed. Check whether the agent was deleted before deleting again.");
        read = true;
        if (listedIn(lists, id)) {
          readdress(handle, lists);
          if (notFound) throw notFound;
          throw new DeleteStillListedError();
        }
        forget(id, lists);
        return notFound ? "already-gone" : "deleted";
      } catch (error) {
        if (classifyWriteError(error) === "rejected") throw refused(error);
        unsettled.add(id);
        // Done by Core's own answer, with no read to contradict it. A read that still lists the agent is the newer fact.
        if (answered && !read) accepted.add(id);
        throw error;
      }
    },
    async agentDeleted(id, signal) {
      const handle = context.handles.get(id);
      if (!handle) { unsettled.delete(id);accepted.delete(id);return true; }
      // A read that began while the request was unanswered may show the lists as they were before it was applied.
      const began = running.has(id);
      const lists = await readLists(context.core(signal ?? new AbortController().signal));
      if (listedIn(lists, id)) {
        readdress(handle, lists);accepted.delete(id);
        // Still listed by a read made after the request answered: it was not deleted. Any other read that still lists it settles nothing.
        if (!began && !running.has(id)) unsettled.delete(id);
        return false;
      }
      forget(id, lists);
      return true;
    },
    deleteUnsettled: id => unsettled.has(id),
    deleteAccepted: id => accepted.has(id),
    async deleteConsequences(id, signal) {
      let children = [...context.children.get(id) ?? []].filter(child => child !== id).map(child => context.handles.get(child)).filter((child): child is Handle => child !== undefined);
      const names = (list: Handle[]) => list.map(child => child.row.name);
      try {
        children = await context.readChildren(id, signal, true);
        // The saved parent set of each child says whether it has another parent. A child addressed by its own ID has none already.
        const others = await Promise.all(children.map(async child => {
          if (!child.sub) return false;
          const config = child.config ?? await context.getConfig(child, signal);
          signal?.throwIfAborted();child.config = config;
          return "parent_ids" in config && config.parent_ids.some(parent => parent !== id);
        }));
        return { children: names(children), orphaned: names(children.filter((_, index) => !others[index])) };
      } catch { return { children: names(children), orphaned: null }; }
    },
  };
}
