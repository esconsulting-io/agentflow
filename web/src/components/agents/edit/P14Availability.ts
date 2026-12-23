// P14 · Scoped availability from the Agents table. Owner: the P14 scene session.
//
import { computed, nextTick, reactive } from "vue";
import type { AgentSummary } from "../../../lib/agents";
import { outcomeOf } from "../../../lib/agents/write-outcome";
import { accessDenied } from "../../../lib/agents/aggregate-save";
import { useAgentScene } from "../scene-context";

/**
 * What is known about an agent's last availability change that did not end confirmed.
 *   rejected     refused, nothing was saved; the same change can be sent again.
 *   not-applied  answered, and a read shows the old setting; the same change can be sent again.
 *   unconfirmed  sent with no confirming read: it may have been applied. A read settles it before
 *                the switch can send anything else.
 */
export interface AvailabilityProblem { agentId: string; name: string; intended: boolean; reset: boolean; kind: "rejected" | "not-applied" | "unconfirmed"; checking: boolean; checkFailed: boolean; /** Core refused for access (403): the page's view of the user's permission was out of date (P16). */ denied?: boolean }
interface AvailabilityState { pending: Record<string, boolean>; problems: Record<string, AvailabilityProblem> }

export function useP14Availability() {
  const scene = useAgentScene(), workspace = scene.workspace;
  const state = scene.state<AvailabilityState>("p14.availability", () => reactive({ pending: {}, problems: {} }));
  const word = (on: boolean) => on ? "on" : "off";
  /** The row the catalog shows now, so a message never quotes a value from before another change. */
  const current = (id: string) => workspace.catalog.value?.agents.find(agent => agent.id === id);
  function apply(row: AgentSummary) {
    const catalog = workspace.catalog.value;
    if (catalog) workspace.catalog.value = { ...catalog, agents: catalog.agents.map(agent => agent.id === row.id ? row : agent) };
  }
  /** Disabling a focused control drops focus; give it back once the control is usable, unless the user moved on. */
  async function restoreFocus(control: HTMLElement | null) {
    if (!control) return;
    await nextTick();
    if (control.isConnected && (document.activeElement === document.body || document.activeElement === null)) control.focus({ preventScroll: true });
  }

  /** Whether the agent's switch can send a change now. */
  const pending = (id: string) => state.value.pending[id] !== undefined;
  const locked = (id: string) => pending(id) || state.value.problems[id]?.kind === "unconfirmed";
  function displayed(agent: AgentSummary) {
    const problem = state.value.problems[agent.id];
    return state.value.pending[agent.id] ?? (problem?.kind === "unconfirmed" ? problem.intended : agent.available);
  }
  async function change(agent: AgentSummary, available: boolean, control: HTMLElement | null = null, reset = false) {
    const store = state.value, repository = scene.repository.value;
    if (locked(agent.id) || !reset && agent.available === available && !agent.availabilitySource?.parent) return;
    store.pending[agent.id] = available;delete store.problems[agent.id];
    workspace.announcement.value = `Saving availability for ${agent.name}.`;
    const outcome = await outcomeOf(() => repository.setAvailability(agent.id, available, reset));
    delete store.pending[agent.id];
    // The scope changed while this was in flight: its answer belongs to a workspace no longer shown.
    // What it saved can still be inherited by the scope now shown, so that scope's list is read again
    // rather than left showing availability from before the write.
    if (scene.repository.value !== repository) { if (outcome.status !== "rejected") void workspace.loadCatalog();return; }
    const problem = (kind: AvailabilityProblem["kind"]): AvailabilityProblem => ({ agentId: agent.id, name: agent.name, intended: available, reset, kind, checking: false, checkFailed: false });
    if (outcome.status === "confirmed") {
      apply(outcome.value);
      workspace.announcement.value = `Availability updated for ${outcome.value.name}.`;
    } else if (outcome.status === "unconfirmed" && outcome.observed) {
      apply(outcome.observed as AgentSummary);store.problems[agent.id] = problem("not-applied");
    } else store.problems[agent.id] = { ...problem(outcome.status === "unconfirmed" ? "unconfirmed" : "rejected"), denied: outcome.status === "rejected" && accessDenied(outcome.error) };
    void restoreFocus(control);
  }
  /** Send a refused change again: the same agent, the same value, the scope this state belongs to. */
  function retry(agentId: string) {
    const problem = state.value.problems[agentId], agent = current(agentId);
    if (!problem || problem.kind === "unconfirmed" || !agent) return;
    return change(agent, problem.intended, null, problem.reset);
  }
  /** Read the availability an unconfirmed change left, without writing again. */
  async function check(agentId: string) {
    const store = state.value, repository = scene.repository.value, problem = store.problems[agentId];
    if (!problem || problem.kind !== "unconfirmed" || problem.checking) return;
    problem.checking = true;
    const read = await outcomeOf(() => repository.readAvailability(agentId, new AbortController().signal));
    problem.checking = false;
    if (scene.repository.value !== repository || store.problems[agentId] !== problem) return;
    if (read.status !== "confirmed") { problem.checkFailed = true;return; }
    apply(read.value);
    if (problem.reset ? read.value.availabilitySource?.local === false : read.value.available === problem.intended && (!read.value.availabilitySource?.parent || read.value.availabilitySource.local)) {
      delete store.problems[agentId];
      workspace.announcement.value = `Availability for ${read.value.name} is ${word(read.value.available)} for ${scene.scope.value}.`;
    } else store.problems[agentId] = { ...problem, kind: "not-applied", checkFailed: false };
  }
  /** A fresh read of the catalog replaces everything these messages were about. */
  function reset() { const store = state.value;for (const id of Object.keys(store.problems)) delete store.problems[id]; }

  const problems = computed(() => Object.values(state.value.problems).filter(problem => current(problem.agentId)));
  function message(problem: AvailabilityProblem): string {
    const still = `${word(current(problem.agentId)?.available ?? !problem.intended)} for ${scene.scope.value}`;
    if (problem.kind === "rejected") return `Couldn’t change availability for ${problem.name}.${problem.denied ? " You don’t have permission to change it." : ""} It is still ${still}.`;
    if (problem.kind === "not-applied") return `The change wasn’t applied. ${problem.name} is still ${still}.`;
    return problem.checkFailed ? `The availability change for ${problem.name} still couldn’t be checked. It may have been applied.` : `The availability change for ${problem.name} was sent but couldn’t be confirmed. It may have been applied.`;
  }
  return { pending, locked, displayed, problem: (id: string) => state.value.problems[id] ?? null, problems, message, change, retry, check, reset };
}
