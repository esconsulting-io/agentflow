// P16 · Permission, scope and feature variants. Owner: the P16 scene session (docs/workflows/scenes/README.md).
//
// The one place a workspace's access variant is derived. Everything else reads what it always
// read: a catalog row's `editable`, the catalog's `permissions`, and `kind`.
//
//   manage          Core authorizes agent changes from one signed permission, `agentflow:admin`
//                   (app/endpoints/principal_guards.py in the Core checkout). It has no roles and no
//                   endpoint that reports the caller's permissions, so the app reads what the access
//                   token grants, the way Core reads it (./grant.ts). Core still decides every
//                   request: this only keeps the page from offering what Core would refuse, and
//                   only when the token is known not to carry the permission.
//   knowledgeBases  Neither Core (`GET /features` reports `goals` only) nor the SDK has a Knowledge
//                   Bases flag. It is this app's own runtime configuration and hides UI only.
//   owner, inherited, unrelated, system, main
//                   come from the catalog read (./catalog.ts), which this module does not change.
import { isTenantAdminScope } from "./grant.ts";
import type { AgentCatalog, AgentSection, AgentSummary } from "../agents.ts";

export interface WorkspaceAccess {
  /** The signed-in user may create, change and delete agents and set their availability. */
  manage: boolean;
  /** The Knowledge Bases section is offered. */
  knowledgeBases: boolean;
}
export const fullAccess: WorkspaceAccess = { manage: true, knowledgeBases: true };
/** Sections this access leaves out of an agent's navigation, on a saved agent and on a new one. Their catalogs are not read either. */
export const hiddenSections = (access: WorkspaceAccess): AgentSection[] => access.knowledgeBases ? [] : ["knowledge-bases"];

/**
 * Whether the user may manage agents, by Core's rule: its tenant-admin permission, exact or by a
 * wildcard that covers it. Only a token that is known not to carry it makes a viewer. When the
 * grants cannot be told (null) the user is not locked out: the page offers what a manager gets, and
 * Core's own refusal is what a control then reports.
 */
export const canManageAgents = (grants: readonly string[] | null) => grants === null || isTenantAdminScope([...grants]);

/** A catalog as a user without management permission may use it: every agent is read, none can be changed. */
export function restrictCatalog(catalog: AgentCatalog, access: WorkspaceAccess): AgentCatalog {
  if (access.manage) return catalog;
  return { ...catalog, agents: catalog.agents.map(agent => ({ ...agent, editable: false })), permissions: { ...catalog.permissions, create: false, availability: false } };
}
const accessKey = Symbol("agent-workspace-access");
/**
 * The repository of a workspace with this access. Only the catalog read changes, so every gate a
 * scene already has (Edit, Save, Delete, assignments, parents, New agent, availability) follows.
 * No operation is removed: a request the page should not have offered is still Core's to refuse.
 */
export function withAccess<R extends { list(signal: AbortSignal): Promise<AgentCatalog>; creationCatalog?(kind: string, signal: AbortSignal): Promise<unknown[]> }>(repository: R, access: WorkspaceAccess): R {
  const fixed = { ...access }, hidden: readonly string[] = hiddenSections(fixed);
  // A manager with every feature on gets the repository's own operations, untouched.
  if (fixed.manage && !hidden.length) return { ...repository, [accessKey]: fixed };
  return {
    ...repository, [accessKey]: fixed,
    list: async (signal: AbortSignal) => restrictCatalog(await repository.list(signal), fixed),
    // A section that is turned off offers nothing, so its catalog is never requested.
    ...(repository.creationCatalog ? { creationCatalog: (kind: string, signal: AbortSignal) => hidden.includes(kind) ? Promise.resolve([]) : repository.creationCatalog!(kind, signal) } : {}),
  };
}
/** The access a repository was given. A repository that was given none (preview data) is not restricted. */
export const accessOf = (repository: object): WorkspaceAccess => (repository as { [accessKey]?: WorkspaceAccess })[accessKey] ?? fullAccess;


export const accessMessages = {
  system: "AgentFlow manages this agent’s settings.",
  viewer: "You have view access. A tenant admin can change this agent’s settings.",
  viewerList: "You have view access. A tenant admin can create agents and change their settings or availability.",
  viewerCreate: "You have view access. A tenant admin can create agents.",
  elsewhere: "This agent’s settings can’t be changed here.",
} as const;
export const isReadOnlySystemAgent = (agent: Pick<AgentSummary, "id" | "kind">) =>
  agent.kind === "system";
/**
 * Why a saved agent cannot be changed here, in one or two sentences, or null when it can.
 * One reason per agent: a system agent before the user's own access, and that before where it was created.
 */
export function readOnlyReason(agent: AgentSummary, input: { scope: string; access: WorkspaceAccess }): string | null {
  if (isReadOnlySystemAgent(agent)) return accessMessages.system;
  if (!input.access.manage) return accessMessages.viewer;
  if (agent.editable) return null;
  if (agent.createdAt === input.scope) return accessMessages.elsewhere;
  // Availability is a separate, scoped setting, changed from the list. The main agent has none.
  return `Created in ${agent.createdAt}. Its settings can be changed there. ${agent.kind === "main" ? "The main agent is always on." : `Availability for ${input.scope} is set in the agents list.`}`;
}
/** A manager sees Edit on a system agent, disabled, with the reason (the row asks for it). Anyone else has no Edit at all. */
export const systemEditLocked = (agent: AgentSummary | null, access: WorkspaceAccess, mode: "demo" | "live") =>
  mode === "live" && access.manage && agent !== null && isReadOnlySystemAgent(agent);
