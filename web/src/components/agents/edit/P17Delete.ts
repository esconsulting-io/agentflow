// P17 · Delete a custom agent: the state every P17 mount shares and the delete itself.
// Owner: the P17 scene session (docs/workflows/scenes/README.md).
//
// The flow (docs/behaviors.json, config.agents.delete.* and config.subagent.delete):
//   Delete agent → one confirmation that names the agent → the confirmation closes → one DELETE,
//   during which the page is busy as during a save → the agent lists are read to confirm it.
//   confirmed    the agent leaves the catalog here, the agents list is shown and says so once;
//   refused      the reason is shown in the Delete agent section; trying again reopens the confirmation;
//   unconfirmed  nothing is sent again, and nothing is saved to the agent (src/lib/agents/scenes/p17.ts).
//                "Check whether it was deleted" reads the lists, and only a read that still shows the
//                agent, after the request has answered, brings Delete agent back. A request that
//                timed out is read again by itself when its answer finally arrives.
import { computed, reactive } from "vue";
import type { AgentSummary } from "../../../lib/agents";
import { DeleteStillListedError, DeleteTimedOutError, consequencesTimeoutMs, createBusyHold, deleteRefusal, deleteTimeoutMs } from "../../../lib/agents/delete";
export { consequenceLines } from "../../../lib/agents/delete";
import type { DeleteConsequences } from "../../../lib/agents/delete";
import { classifyWriteError } from "../../../lib/agents/write-outcome";
import { useAgentScene } from "../scene-context";
import { useP14Parents } from "./P14Parents";
import { leaveCreationSetup } from "../../../lib/agents/create";

/** What the last delete of an agent left on its page. */
export interface DeleteNotice {
  /** refused: nothing was deleted. unconfirmed: unknown until a read. listed: a read after the delete still shows the agent. */
  kind: "refused" | "unconfirmed" | "listed";
  text: string;
}
export interface DeleteState {
  /** The agent whose confirmation is being prepared: what the delete would do to other agents is being read. */
  preparing: string | null;
  /** The agent whose confirmation is open, and what deleting it does to the agents it is a parent of. */
  confirming: { id: string; name: string; consequences: DeleteConsequences } | null;
  /** The agent whose delete, or check, is in flight. One at a time. */
  pending: { id: string; name: string; phase: "deleting" | "checking" } | null;
  notices: Record<string, DeleteNotice>;
  /** Said on the agents list after a delete, until the list is left. */
  done: string | null;
  /** Agents Core deleted (its answer said so) that left the catalog here before any list read succeeded, by name. A later read settles how the remaining agents are addressed. */
  accepted: Record<string, string>;
}
type Scene = ReturnType<typeof useAgentScene>;
const createState = (): DeleteState => reactive({ preparing: null, confirming: null, pending: null, notices: {}, done: null, accepted: {} });
const unknown = (name: string) => `Couldn’t confirm that ${name} was deleted. It may already be gone. Check before deleting again.`;
const stillListed = (name: string) => `${name} wasn’t deleted. It is still listed in AgentFlow.`;
/** An abort signal for a read, on a timer the page owns. */
function timeoutSignal(ms: number) { const controller = new AbortController();setTimeout(() => controller.abort(new DOMException("The read took too long.", "TimeoutError")), ms);return controller.signal; }
/** P14's confirmed parents of an agent, when it has read them (`useP14Parents().stateFor`). */
type ParentsOf = (id: string) => { confirmed: string[] | null };

/** The shared delete state for the current workspace scope. Usable from any component inside AgentsWorkspace. */
export function useP17DeleteState() { return useAgentScene().state("p17.delete", createState); }

/** True for an agent this workspace may delete: a custom specialist it can edit, in a live workspace. */
export const deletable = (agent: AgentSummary | null, mode: "demo" | "live"): agent is AgentSummary => mode === "live" && agent !== null && agent.kind === "specialist" && agent.editable;

/** Close a confirmation that is open or being prepared. Nothing was sent. */
export function closeConfirmation(state: DeleteState) { state.preparing = null;state.confirming = null; }

/**
 * The agent is gone: take it out of the catalog here. Someone still on its page is shown the agents
 * list, which says so; on the list it is said there. Its address is replaced, so Back does not return to it.
 */
function finish(scene: Scene, state: DeleteState, agent: { id: string; name: string }, repository: Scene["repository"]["value"], message: string, parentsOf: ParentsOf) {
  delete state.notices[agent.id];
  // An answer for a workspace scope that has been left changes nothing here.
  if (scene.repository.value !== repository) return;
  // Confirmed deletion also retires unfinished scope setup for this agent.
  if (scene.creation.value.snapshot().createdId === agent.id) leaveCreationSetup(scene.creation.value);
  const workspace = scene.workspace, catalog = workspace.catalog.value, route = workspace.route.value;
  if (catalog) workspace.catalog.value = { ...catalog, agents: catalog.agents.filter(item => item.id !== agent.id) };
  // The parents P14 confirmed earlier in this session for an agent it was a parent of no longer include it.
  for (const other of catalog?.agents ?? []) { const known = parentsOf(other.id);if (known.confirmed?.includes(agent.id)) known.confirmed = known.confirmed.filter(id => id !== agent.id); }
  if (route.kind === "list") state.done = message;
  if (route.kind === "detail" && route.agentId === agent.id) { state.done = message;workspace.navigateTo(workspace.listPath.value, true, true); }
  workspace.announcement.value = message;
}

/**
 * Read what an unconfirmed delete did, without writing and without holding the page: on arriving at
 * the agents list, and when a request that timed out finally answers. An agent the lists no longer
 * show leaves the catalog and the list says so. One they still show stays, and its delete stays
 * unconfirmed while its request is unanswered. A read that fails changes nothing: the agent's own
 * page still offers the check.
 */
export async function settleUnconfirmedDelete(scene: Scene, state: DeleteState, id: string, parentsOf: ParentsOf) {
  const repository = scene.repository.value, workspace = scene.workspace, notice = state.notices[id];
  if (notice?.kind !== "unconfirmed" || state.pending?.id === id) return;
  const name = workspace.catalog.value?.agents.find(agent => agent.id === id)?.name;
  let gone: boolean;
  try { gone = await repository.agentDeleted(id, timeoutSignal(deleteTimeoutMs)); } catch { return; }
  if (scene.repository.value !== repository || state.notices[id] !== notice || state.pending?.id === id) return;
  if (gone) { if (name) finish(scene, state, { id, name }, repository, `${name} was deleted.`, parentsOf);else delete state.notices[id];return; }
  if (repository.deleteUnsettled(id)) return;
  // Still listed, and the request has answered: it was not deleted. Its own page says so; elsewhere there is nothing to say.
  if (workspace.route.value.agentId === id && name) state.notices[id] = { kind: "listed", text: stillListed(name) };else delete state.notices[id];
}
export async function settleUnconfirmedDeletes(scene: Scene, state: DeleteState, parentsOf: ParentsOf) {
  for (const id of Object.keys(state.notices)) await settleUnconfirmedDelete(scene, state, id, parentsOf);
  // An agent that already left the catalog on Core's answer: the lists are read once more, quietly, so every
  // remaining agent is addressed from them. If they still show it after all, the catalog is read again.
  const repository = scene.repository.value;
  for (const id of Object.keys(state.accepted)) {
    let gone: boolean;
    try { gone = await repository.agentDeleted(id, timeoutSignal(deleteTimeoutMs)); } catch { continue; }
    if (scene.repository.value !== repository) return;
    delete state.accepted[id];
    if (!gone) void scene.workspace.loadCatalog();
  }
}
/**
 * A delete Core answered as done is known, whether or not the lists could be read afterwards. Once the
 * user has left that agent's page it is not shown as an agent anywhere: it leaves the catalog here, and
 * the agents list says it was deleted. Its own page keeps saying the delete could not be confirmed, with
 * the check, because that page is still open on it. Sends nothing.
 */
export function dropAcceptedDeletes(scene: Scene, state: DeleteState, parentsOf: ParentsOf) {
  const repository = scene.repository.value, workspace = scene.workspace;
  if (repository.mode !== "live") return;
  for (const id of Object.keys(state.notices)) {
    // Called only once that agent's page has been left (./P17DeleteAgent.vue), and a delete is "accepted" only while it is unconfirmed.
    if (!repository.deleteAccepted(id)) continue;
    const name = workspace.catalog.value?.agents.find(agent => agent.id === id)?.name;
    if (!name) continue;
    state.accepted[id] = name;
    finish(scene, state, { id, name }, repository, `${name} was deleted.`, parentsOf);
  }
}

export function useP17Delete() {
  const scene = useAgentScene(), workspace = scene.workspace, state = useP17DeleteState();
  // A parent change saves at once from this same page (P14). A delete is not started over one in flight.
  const parents = useP14Parents();
  /** The one hold this scope's deletes have on the workspace's busy flag. */
  const hold = createBusyHold({ get: () => workspace.busy.value, set: value => { workspace.busy.value = value; } });
  /** The open agent, when it can be deleted here. */
  const target = computed(() => { const agent = workspace.selected.value;return deletable(agent, scene.repository.value.mode) ? agent : null; });
  const notice = computed(() => target.value ? state.value.notices[target.value.id] ?? null : null);
  const pending = computed(() => target.value && state.value.pending?.id === target.value.id ? state.value.pending : null);

  /**
   * Open the confirmation. No write is sent: the saved parents of the agents it is a parent of are
   * read first, so the confirmation can say which would be left with none. Refused while anything
   * is being saved or deleted, and while an earlier delete is unconfirmed.
   */
  async function request() {
    const agent = target.value, current = state.value, repository = scene.repository.value;
    if (!agent || current.pending || current.preparing || current.confirming || workspace.busy.value || parents.stateFor(agent.id).pending || current.notices[agent.id]?.kind === "unconfirmed") return;
    current.preparing = agent.id;
    const consequences = await repository.deleteConsequences(agent.id, timeoutSignal(consequencesTimeoutMs)).catch(() => ({ children: [], orphaned: null }));
    // Left, cancelled, or something else started meanwhile: no confirmation opens for an agent that is not the one in view.
    if (current.preparing !== agent.id || scene.repository.value !== repository || state.value !== current) return;
    current.preparing = null;
    if (target.value?.id !== agent.id || workspace.busy.value || current.pending) return;
    current.confirming = { id: agent.id, name: agent.name, consequences };
  }
  function cancel() { closeConfirmation(state.value); }
  /** The confirmation closes first; then one delete is sent. A second activation finds nothing to confirm. */
  function confirm() {
    const current = state.value, agent = current.confirming;
    if (!agent) return;
    current.confirming = null;
    void run(agent, "deleting");
  }
  /** Read what an unconfirmed delete did. Sends no write. */
  function check() {
    const agent = target.value;
    if (agent && state.value.notices[agent.id]?.kind === "unconfirmed") void run({ id: agent.id, name: agent.name }, "checking");
  }

  async function run(agent: { id: string; name: string }, phase: "deleting" | "checking") {
    const current = state.value, repository = scene.repository.value;
    // The page is busy as during a save: Edit, Save, Cancel and leaving wait for the answer. The hold
    // is refused while anything else is busy. Every request below is bounded (lib/agents/delete.ts),
    // so the `finally` that gives the hold back always runs, within the time limit.
    if (current.pending || !hold.take()) return;
    current.pending = { ...agent, phase };
    try {
      if (phase === "deleting") {
        const result = await repository.deleteAgent(agent.id);
        finish(scene, current, agent, repository, result === "already-gone" ? `${agent.name} had already been deleted.` : `${agent.name} was deleted.`, parents.stateFor);
      } else {
        // A check is a read: it is aborted when it takes too long, and then nothing new is known.
        const gone = await repository.agentDeleted(agent.id, timeoutSignal(deleteTimeoutMs));
        if (gone) finish(scene, current, agent, repository, `${agent.name} was deleted.`, parents.stateFor);
        // Still listed while the request that timed out is unanswered: it may yet be deleted.
        else if (repository.deleteUnsettled(agent.id)) current.notices[agent.id] = { kind: "unconfirmed", text: `${agent.name} is still listed, but the delete request hasn’t answered yet. Check again in a moment.` };
        else current.notices[agent.id] = { kind: "listed", text: stillListed(agent.name) };
      }
    } catch (error) {
      current.notices[agent.id] = phase === "checking" ? { kind: "unconfirmed", text: `Still couldn’t check whether ${agent.name} was deleted. It may already be gone.` }
        : classifyWriteError(error) === "rejected" ? { kind: "refused", text: `Couldn’t delete ${agent.name}. ${deleteRefusal(error)} Nothing was deleted.` }
        : error instanceof DeleteStillListedError ? { kind: "unconfirmed", text: `AgentFlow accepted the delete, but ${agent.name} is still listed. Check before deleting again.` }
        : { kind: "unconfirmed", text: unknown(agent.name) };
      // The request is still on its way. When it answers, what it did is read, wherever the user is by then.
      if (error instanceof DeleteTimedOutError) void error.answered.then(() => settleUnconfirmedDelete(scene, current, agent.id, parents.stateFor));
    } finally {
      current.pending = null;hold.release();
    }
  }
  return { scene, state, target, notice, pending, request, cancel, confirm, check };
}
