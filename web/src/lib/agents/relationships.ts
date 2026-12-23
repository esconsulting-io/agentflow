import {
  assignAgentSubAgentsApiV1AgentsAgentIdSubAgentsSubAgentIdPut as assignChild,
  unassignAgentSubAgentsApiV1AgentsAgentIdSubAgentsSubAgentIdDelete as removeChild,
  deleteScopedResourceBindingApiV1AdminScopesResourceBindingsDelete as deleteBinding,
  putScopedResourceBindingApiV1AdminScopesResourceBindingsPut as saveBinding,
  updateAgentApiV1AgentsAgentIdPatch as updateAgent,
} from "@es-agentflow/sdk";
// Both are immediate writes, outside the edit session: a parent change sends the specialist's
// complete parent set, an availability change sends one scoped binding. Each is followed by a read
import { AgentFlowError } from "../responses/errors.ts";
import type { AgentSummary } from "../agents.ts";
import { refuseWhileDeleteUnsettled } from "./delete.ts";
import { operations } from "./errors.ts";
import type { SdkAgentsContext } from "./sdk-context.ts";
import { availability, sameScope } from "./sdk-context.ts";
import { WriteRejectedError, WriteUnconfirmedError, confirmRead, isDefiniteRejection } from "./write-outcome.ts";

export interface RelationshipsRepository {
  readChildAgents(id: string, signal: AbortSignal): Promise<string[]>;
  readChildAgentAssignments(id: string, signal: AbortSignal): Promise<ChildAgent[]>;
  setChildAssignment(parentId: string, childId: string, assigned: boolean): Promise<boolean>;
  readChildAssignment(parentId: string, childId: string, signal: AbortSignal): Promise<boolean>;
  /**
   * SDK: `admin.scopes.upsert_resource_binding` at the selected scope, an `add` binding for
   * available and a `remove` binding for unavailable, keeping the binding's other facts (where the
   * agent was created). Then the effective configuration is read. Resolves the agent's row as that
   * read shows it. When the read succeeds but shows the old setting it rejects with
   * WriteUnconfirmedError whose `observed` is that row: nothing is left unknown. The specialist's
   * delegation flag (`subagents.set_enabled`) is never written.
   */
  setAvailability(id: string, available: boolean, reset?: boolean): Promise<AgentSummary>;
  /** Reads the effective configuration again and resolves the agent's row as it shows it. Writes nothing. */
  readAvailability(id: string, signal: AbortSignal): Promise<AgentSummary>;
  saveParents(id: string, parentIds: string[], expectedParents?: readonly string[]): Promise<string[]>;
  readParents(id: string, signal: AbortSignal): Promise<string[]>;
}
export interface ChildAgent { id: string; name: string }

export class ParentSetChangedError extends WriteRejectedError {
  readonly savedParents: readonly string[];

  constructor(savedParents: readonly string[]) {
    super("Parent agents changed before the request was sent.");
    this.savedParents = savedParents;
  }
}
/** Every operation of RelationshipsRepository. Keep it complete: the compiler rejects a missing name. */
export const relationshipsOperations = operations<RelationshipsRepository>()(["readChildAgents", "readChildAgentAssignments", "setChildAssignment", "readChildAssignment", "setAvailability", "readAvailability", "saveParents", "readParents"]);

const sameSet = (a: readonly string[], b: readonly string[]) => a.length === b.length && new Set(a).size === new Set([...a, ...b]).size;

export function sdkRelationships(context: SdkAgentsContext): RelationshipsRepository {
  const { scope } = context;
  const unsettled = new Map<string, symbol>();
  const pending = new Set<string>();

  async function readChildAgentAssignments(id: string, signal: AbortSignal) {
    signal.throwIfAborted();
    context.handle(id);
    const read = async () => {
      const attempt = new AbortController();
      const active = AbortSignal.any([signal, attempt.signal]);
      try {
        return (await context.readChildren(id, active)).map(child => ({ id: child.id, name: child.row.name }));
      } finally {
        attempt.abort();
      }
    };
    try {
      return await read();
    } catch (error) {
      signal.throwIfAborted();
      if (!(error instanceof AgentFlowError) || ![502, 503, 504].includes(error.status_code ?? 0) ||
          error.retryable === false || error.retry_after_seconds !== null || error.response?.headers.has("Retry-After") ||
          globalThis.navigator?.onLine === false) throw error;
      return await read();
    }
  }

  async function changeParentAssignments<T>(id: string, write: () => Promise<T>): Promise<T> {
    if (pending.has(id)) throw new WriteRejectedError("Another relationship change for this agent is still saving.");
    if (unsettled.has(id)) throw new WriteRejectedError("Check this agent’s saved relationships before changing them again.");
    pending.add(id);
    try {
      return await write();
    } finally {
      pending.delete(id);
    }
  }

  async function readParents(id: string, signal: AbortSignal) {
    const reconciliation = pending.has(id) ? undefined : unsettled.get(id);
    const value = context.handle(id);
    const config = await context.retrieveAgent(value, signal);
    signal.throwIfAborted();
    if (reconciliation && unsettled.get(id) === reconciliation) unsettled.delete(id);
    return [...config.parent_ids];
  }

  return {
    readChildAgentAssignments,
    async readChildAgents(id, signal) {
      return (await readChildAgentAssignments(id, signal)).map(child => child.name);
    },
    async readChildAssignment(parentId, childId, signal) {
      return (await readParents(childId, signal)).includes(parentId);
    },
    setChildAssignment(parentId, childId, assigned) {
      return changeParentAssignments(childId, async () => {
        refuseWhileDeleteUnsettled(context, parentId);
        refuseWhileDeleteUnsettled(context, childId);
        context.handle(parentId, true);
        const child = context.handle(childId, true);
        if (parentId === childId || child.row.kind !== "specialist") {
          throw new WriteRejectedError("This child agent relationship can’t be changed.");
        }
        const writer = context.writer();
        try {
          await writer.send(async () => {
            if (assigned) await assignChild({ ...writer.request(), path: { agent_id: parentId, sub_agent_id: childId } });
            else await removeChild({ ...writer.request(), path: { agent_id: parentId, sub_agent_id: childId } });
          });
        } catch (error) {
          if (!isDefiniteRejection(error)) unsettled.set(childId, Symbol());
          throw error;
        }
        unsettled.set(childId, Symbol());
        const saved = await confirmRead(() => context.retrieveAgent(child), "The child agent relationship couldn’t be confirmed.");
        unsettled.delete(childId);
        const observed = saved.parent_ids.includes(parentId);
        if (observed !== assigned) throw new WriteUnconfirmedError("The saved child agent relationship differs from the requested change.", { observed });
        return observed;
      });
    },
    async setAvailability(id, available, reset = false) {
      if (reset && !scope) throw new Error("Tenant availability cannot be reset.");
      // An agent whose delete is unsettled may not exist: nothing is written for it, with the reason every writer gives.
      refuseWhileDeleteUnsettled(context, id);
      const value = context.handle(id);if (value.row.kind !== "specialist" || !context.effective) throw new Error("Availability cannot be changed for this agent.");
      if (!scope && context.options.tenantAvailability) {
        const writer = context.writer();
        await writer.send(() => updateAgent({ ...writer.request(), path: { agent_id: id }, body: { available } }));
        const saved = await confirmRead(() => context.retrieveAgent(value), "Availability was not confirmed. Reload before retrying.");
        Object.assign(value.row, { available: saved.available, availabilitySetAt: "Tenant" });
        if (saved.available !== available) throw new WriteUnconfirmedError("The availability change was answered but is not shown as saved.", { observed: { ...value.row } });
        return { ...value.row };
      }
      if (!scope) throw new Error("Choose a scope before changing runtime availability.");
      const writer = context.writer();
      // Scoped runtime availability is independent of the sub-agent's parent delegation flag.
      const existing = context.effective.resource_bindings.find(binding => binding.resource_type === "sub_agent" && binding.resource_id === id && sameScope(binding, scope.scope));
      if (reset) {
        if (!existing || !value.row.availabilitySource?.local || existing.binding_document.scoped_creation === true) throw new Error("No local availability override.");
        await writer.send(() => deleteBinding({ ...writer.request(), query: {
          provider_id: context.options.providerId, scope_type: scope.scope.scope_type, scope_id: scope.scope.scope_id,
          path: scope.path.map(ref => ref.scope_type + ':' + ref.scope_id), resource_type: 'sub_agent', resource_id: id,
        } }));
      } else await writer.send(() => saveBinding({ ...writer.request(), body: { ...context.target(), scope_type: scope.scope.scope_type, scope_id: scope.scope.scope_id, path: scope.path, resource_type: "sub_agent", resource_id: id, binding_action: available ? "add" : "remove", binding_document: { ...existing?.binding_document, enabled: available } } }));
      context.effective = await confirmRead(() => context.effectiveConfig(), "Availability was not confirmed. Reload before retrying.");
      Object.assign(value.row, availability(id, context.effective, scope));
      if (reset ? value.row.availabilitySource?.local !== false : value.row.available !== available || (!value.row.availabilitySource?.local && !!value.row.availabilitySource?.parent)) throw new WriteUnconfirmedError("The availability change was answered but is not shown as saved.", { observed: { ...value.row } });
      return { ...value.row };
    },
    async readAvailability(id, signal) {
      if (!scope && context.options.tenantAvailability) {
        const value = context.handle(id), saved = await context.retrieveAgent(value, signal);
        signal.throwIfAborted();
        Object.assign(value.row, { available: saved.available, availabilitySetAt: "Tenant" });
        return { ...value.row };
      }
      const value = context.handle(id), effective = await context.effectiveConfig(signal);
      signal.throwIfAborted();
      context.effective = effective;Object.assign(value.row, availability(id, effective, scope));
      return { ...value.row };
    },
    saveParents(id, parentIds, expectedParents) {
      return changeParentAssignments(id, async () => {
        const value = context.handle(id, true);
        if (value.row.kind === "main") throw new WriteRejectedError("Parent agents can be set only for a specialist.");
        if (parentIds.includes(id)) throw new WriteRejectedError("An agent can’t be its own parent.");
        if (new Set(parentIds).size !== parentIds.length) throw new WriteRejectedError("A parent agent can be chosen only once.");
        const writer = context.writer();
        const before = await context.retrieveAgent(value);
        if (expectedParents && !sameSet(before.parent_ids, expectedParents)) throw new ParentSetChangedError(before.parent_ids);
        let accepted = 0;
        try {
          for (const parent of parentIds.filter(parent => !before.parent_ids.includes(parent))) {
            await writer.send(() => assignChild({ ...writer.request(), path: { agent_id: parent, sub_agent_id: id } }));accepted++;
          }
          for (const parent of before.parent_ids.filter(parent => !parentIds.includes(parent))) {
            await writer.send(() => removeChild({ ...writer.request(), path: { agent_id: parent, sub_agent_id: id } }));accepted++;
          }
        } catch (error) {
          value.config = before;
          if (accepted || !isDefiniteRejection(error)) unsettled.set(id, Symbol());
          if (accepted) throw new WriteUnconfirmedError("Some parent assignments were saved before a later request failed. Check saved parents before retrying.",{cause:error});
          throw error;
        }
        value.config = before;
        unsettled.set(id, Symbol());
        const saved = await confirmRead(() => context.retrieveAgent(value), "The parent agents were not confirmed. Read the agent before retrying.");
        const ids = saved.parent_ids;
        unsettled.delete(id);
        if (!sameSet(ids, parentIds)) throw new WriteUnconfirmedError("The saved parent agents differ from the requested selection.", { observed: ids });
        return ids;
      });
    },
    readParents,
  };
}

// ---- What the Config page shows. Pure, so the page and the unit tests share one rule. ------------

export interface ParentChoice { id: string; name: string }
const byMainThenName = (a: AgentSummary, b: AgentSummary) => Number(b.kind === "main") - Number(a.kind === "main") || a.name.localeCompare(b.name) || a.id.localeCompare(b.id);
/**
 * The agents offered as parents of `selfId`: every agent in the workspace except the agent itself
 * and system agents, the main agent first. A system agent that is already a saved parent stays on
 * show so that it can be removed.
 */
export function parentChoices(agents: readonly AgentSummary[], selfId: string, selectedIds: readonly string[]): ParentChoice[] {
  return agents.filter(agent => agent.id !== selfId && (agent.kind !== "system" || selectedIds.includes(agent.id))).sort(byMainThenName).map(agent => ({ id: agent.id, name: agent.name }));
}
export interface ParentResource { id: string; label: string; description?: string; unavailableReason?: string }
/**
 * The rows of the "Parent agents" assignment: every agent of the workspace except the agent itself,
 * the main agent first, then every saved parent this workspace cannot name. An agent that cannot be
 * newly chosen carries the reason: a system agent, or one in `blocked` (a parent Core has refused,
 * with why). A saved parent stays removable whatever its reason. Never an ID as a label.
 */
export function parentResources(agents: readonly AgentSummary[], selfId: string, selectedIds: readonly string[], blocked: Readonly<Record<string, string>> = {}): ParentResource[] {
  const known = agents.filter(agent => agent.id !== selfId).sort(byMainThenName).map(agent => {
    const reason = blocked[agent.id] ?? (agent.kind === "system" ? "System agents can’t be chosen as parents here" : undefined);
    const description = agent.kind === "main" ? "Main agent" : agent.description;
    return { id: agent.id, label: agent.name, ...(description ? { description } : {}), ...(reason ? { unavailableReason: reason } : {}) };
  });
  const hidden = hiddenParents(agents, selfId, selectedIds);
  return [...known, ...hidden.map((id, index) => ({ id, label: hidden.length > 1 ? `Agent not shown here (${index + 1})` : "Agent not shown here", unavailableReason: "Not in this workspace" }))];
}
/** A parent change in words: "add Billing Specialist as a parent". `done` gives "Added Billing Specialist as a parent". */
export function describeParentChange(before: readonly string[], after: readonly string[], name: (id: string) => string | undefined, done = false): string {
  const added = after.filter(id => !before.includes(id)), removed = before.filter(id => !after.includes(id));
  const one = (id: string) => name(id) ?? "an agent not shown here";
  const text = added.length === 1 && !removed.length ? `${done ? "Added" : "add"} ${one(added[0])} as a parent`
    : removed.length === 1 && !added.length ? `${done ? "Removed" : "remove"} ${one(removed[0])} as a parent`
    : `${done ? "Changed" : "change"} the parent agents`;
  return text;
}
/** Saved parents this workspace cannot name. They are kept in every set that is sent. The agent itself is never one. */
export function hiddenParents(agents: readonly AgentSummary[], selfId: string, selectedIds: readonly string[]): string[] {
  return selectedIds.filter(id => id !== selfId && !agents.some(agent => agent.id === id));
}
/** The saved parents as one line: names in the order of the choices, then a count of any that cannot be named. */
export function parentSummary(agents: readonly AgentSummary[], selfId: string, selectedIds: readonly string[]): string {
  const names = parentChoices(agents, selfId, selectedIds).filter(choice => selectedIds.includes(choice.id)).map(choice => choice.name);
  const hidden = hiddenParents(agents, selfId, selectedIds).length;
  return [...names, ...(hidden ? [`${hidden} ${hidden === 1 ? "agent" : "agents"} not shown in this workspace`] : [])].join(", ") || "None";
}
/**
 * Core's reason for refusing a parent set, in the app's words. Null when the error is not a
 * refusal this page can explain. Core names the agent by ID; the page names it, or leaves it out.
 * `added` is what the refused change was adding, to tell an agent that has just gone from a saved parent that has.
 */
export function parentRefusal(error: unknown, name: (id: string) => string | undefined, added: readonly string[] = []): string | null {
  const status = typeof error === "object" && error !== null ? (error as { status_code?: unknown }).status_code : undefined;
  if (typeof status !== "number" || status < 400 || status >= 500 || !(error instanceof Error)) return null;
  // Core answers a refusal as `detail: "…"`, or for request validation as a list of problems; the
  // SDK's message is the detail string, or the whole body when detail is a list. Either way it holds the reason.
  const body = (error as Error & {body?:{detail?:unknown}}).body;
  const message = Array.isArray(body?.detail) ? body.detail.flatMap(item=>item&&typeof item==="object"&&"msg"in item&&typeof item.msg==="string"?[item.msg]:[]).join("; ") : error.message;
  const structured=error as Error&{code?:string;body?:{details?:{agent_id?:unknown};detail?:{details?:{agent_id?:unknown}}}};
  const missingId=structured.body?.details?.agent_id??structured.body?.detail?.details?.agent_id;
  if(structured.code==='agent_not_found'&&typeof missingId==='string'&&added.includes(missingId))return `${name(missingId)??'That agent'} no longer exists.`;
  if(structured.code==='agent_cycle'&&added.length===1)return `${name(added[0])?`Adding ${name(added[0])}`:'That change'} would create a loop of agents handing work to each other.`;
  const cycle = /Parent agent '([^']+)' would create a relationship cycle/.exec(message);
  if (cycle) { const parent = name(cycle[1]);return `${parent ? `Adding ${parent}` : "That change"} would create a loop of agents handing work to each other.`; }
  if (/at least one parent/i.test(message)) return "This agent needs at least one parent agent.";
  const missing = /Parent agents not found: ([^"\\]+)/i.exec(message)?.[1].split(",").map(id => id.trim()) ?? [];
  // The agent being added is the one that is gone: say so. Otherwise it is a parent already in the saved set, which has a row to remove.
  const goneNow = missing.find(id => added.includes(id));
  if (goneNow) return `${name(goneNow) ?? "That agent"} no longer exists.`;
  if (missing.length) return "A saved parent agent no longer exists. Remove it from the list first.";
  return null;
}
