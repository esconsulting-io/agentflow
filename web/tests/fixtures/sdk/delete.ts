// Synthetic Core wire handlers: agent deletion (DELETE /api/v1/agent/{root}[/subagents/{sub}]). Owner: P17 (see docs/workflows/scenes/README.md).
// Shapes must follow the installed SDK 2.2.23 parsers; never invent a response shape.
//
// The answers follow the Core checkout of 2026-09-02:
//   DELETE /agent/{id}/subagents/{subagent_id}   app/endpoints/subagents.py delete_sub_agent and
//   framework/services/subagent_service.py SubAgentService.delete_sub_agent, in Core's order:
//     404 "Sub-agent not found"                                         the agent does not exist (already deleted)
//     403 "Cannot delete MainAgent"
//     403 "Only a sub-agent's creator or a tenant admin may delete it."  see `denyDelete`
//     404 "Parent agent '{id}' not found"
//     404 "Sub-agent '{id}' is not assigned to parent agent '{id}'"      addressed under an agent that is not its parent
//     403 "Cannot delete system agents"
//     204 with no body. The agent row is deleted; its parent and child relationships go with it
//         (agent_subagents has ON DELETE CASCADE on both columns). Children are not deleted and
//         nothing refuses a delete because the agent still has children or is a child's only parent.
//   DELETE /agent/{id}                           app/endpoints/management.py remove_agent, in Core's order:
//     403 "Tenant admin permission required for agent control-plane changes."   see `denyDelete`: here being the creator is not enough
//     404 "Agent with ID '{id}' not found", 403 "Cannot delete system agent '{id}'. System agents are protected.",
//     200 { message, agent_id }. The SDK's `agents.delete` ignores the body.
// Core's delete does not touch scoped resource bindings, so the fixture leaves them too.
import type { WireDomain } from "./types.ts";
import type { WireState } from "./state.ts";
import { specialistId } from "./state.ts";

const denied = new WeakMap<WireState, Set<string>>();
/** The signed-in user is neither this agent's creator nor a tenant admin: Core refuses the delete with 403, at either address. */
export function denyDelete(state: WireState, id: string) { denied.set(state, new Set([...(denied.get(state) ?? []), id])); }
/**
 * Lists the seeded specialist in `GET /agents` too, as Core does for every active agent (app/endpoints/meta.py
 * list_agents), so that the specialists listed under it are read. The fixture's default lists root agents only;
 * listing every agent by default changes what two foundation fixture tests count, so it is opt-in here.
 */
export function listSpecialistAsCore(state: WireState) {
  const row = state.subs.find(agent => agent.id === specialistId);
  if (row && !state.roots.some(agent => agent.id === row.id)) state.roots.push({ id: row.id, name: row.name, display_name: row.display_name, description: row.description, metadata: {}, is_system: false });
}
/** True while the agent exists in the synthetic Core. */
export const agentExists = (state: WireState, id: string) => state.roots.some(agent => agent.id === id) || state.subs.some(agent => agent.id === id);

/** Deletes the agent row. Relationships cascade: it stops being a parent of its children, which are kept. */
function remove(state: WireState, id: string) {
  for (const list of [state.subs, state.roots] as { id: string }[][]) { const index = list.findIndex(agent => agent.id === id);if (index >= 0) list.splice(index, 1); }
  delete state.configs[id];state.parents.delete(id);state.prompts.delete(id);
  for (const [child, saved] of Object.entries(state.configs) as [string, { parent_ids?: string[] }][]) {
    if (!saved.parent_ids?.includes(id)) continue;
    saved.parent_ids = saved.parent_ids.filter(parent => parent !== id);
    // The fixture addresses a specialist under one parent; move it to one that remains.
    if (state.parents.get(child) === id) { if (saved.parent_ids.length) state.parents.set(child, saved.parent_ids[0]);else state.parents.delete(child); }
    // Core retains the child and exposes it in the admin catalog as unassigned.
    if (!saved.parent_ids.length) {
      const row = state.subs.find(agent => agent.id === child);
      if (row && !state.roots.some(agent => agent.id === child)) state.roots.push({ id: child, name: row.name, display_name: row.display_name, description: row.description, metadata: {}, is_system: row.is_system_agent });
    }
  }
}

export const deleteDomain: WireDomain = {
  name: "delete",
  handle(request) {
    const { method, path, state } = request;
    if (method !== "DELETE") return undefined;
    const isMain = (id: string) => state.roots.some(agent => agent.id === id && agent.name === "MainAgent");
    const specialist = /^\/api\/v1\/agent\/([^/]+)\/subagents\/([^/]+)$/.exec(path);
    if (specialist) {
      const [, parent, id] = specialist;
      if (!agentExists(state, id)) return request.fail(404, "Sub-agent not found");
      if (isMain(id)) return request.fail(403, "Cannot delete MainAgent");
      if (denied.get(state)?.has(id)) return request.fail(403, "Only a sub-agent's creator or a tenant admin may delete it.");
      if (!agentExists(state, parent)) return request.fail(404, `Parent agent '${parent}' not found`);
      if (!(state.configs[id] as { parent_ids?: string[] } | undefined)?.parent_ids?.includes(parent)) return request.fail(404, `Sub-agent '${id}' is not assigned to parent agent '${parent}'`);
      if (state.subs.find(agent => agent.id === id)?.is_system_agent) return request.fail(403, "Cannot delete system agents");
      if (request.writesEnabled) remove(state, id);
      return request.empty();
    }
    const root = /^\/api\/v1\/agent\/([^/]+)$/.exec(path);
    if (root) {
      const id = root[1], agent = state.roots.find(item => item.id === id);
      if (denied.get(state)?.has(id)) return request.fail(403, "Tenant admin permission required for agent control-plane changes.");
      if (!agentExists(state, id)) return request.fail(404, `Agent with ID '${id}' not found`);
      if (isMain(id) || agent?.is_system || state.subs.find(item => item.id === id)?.is_system_agent) return request.fail(403, `Cannot delete system agent '${id}'. System agents are protected.`);
      const name = agent?.name ?? state.subs.find(item => item.id === id)?.name ?? id;
      if (request.writesEnabled) remove(state, id);
      return request.reply({ message: `Agent '${name}' deleted successfully`, agent_id: id });
    }
    return undefined;
  },
};
