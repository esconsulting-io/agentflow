// Shapes must follow the installed SDK 2.2.23 parsers; never invent a response shape.
//
// Core 0.3.0a140 allows an empty parent set without disabling the specialist. Duplicates
// answer 422, a missing parent 404, and a self parent or relationship cycle 409.
import type { WireDomain } from "./types.ts";
import type { WireState } from "./state.ts";
import { catalogRevision, config, promptBlock, rootId, subRow } from "./state.ts";
import { instructionsDomain } from "./instructions.ts";
import { resourcesDomain } from "./resources.ts";

/** Adds another specialist under the seeded root agent, with its own saved config (SubAgent and SubAgentConfig). */
export function seedSpecialist(state: WireState, options: { id: string; name: string; description?: string; parentIds?: string[]; system?: boolean; /** Also list it in `GET /agents`, as Core does, so that its own specialists are listed under it. */ listed?: boolean }) {
  const internal = options.name.toLowerCase().replace(/[^a-z0-9]+/g, "-");
  state.subs.push({ ...subRow(), id: options.id, name: internal, label: options.name, display_name: options.name, description: options.description ?? `${options.name} description`, is_system_agent: options.system ?? false });
  state.parents.set(options.id, rootId);
  if (options.listed) state.roots.push({ id: options.id, name: internal, display_name: options.name, description: options.description ?? `${options.name} description`, metadata: {}, is_system: false });
  state.configs[options.id] = { ...config(internal, true), parent_ids: [...(options.parentIds ?? [rootId])] } as never;
  // Its own prompt state (AgentPromptConfig and one instruction block), so its detail page loads.
  const block = { ...promptBlock(), owner_agent_id: options.id, body: `${options.name} instructions.` };
  state.prompts.set(options.id, { config: { agent_name: internal, prompt_block_ids: [block.id], effective_prompt_block_ids: [block.id], scope: "tenant_default", configuration_source: "user", revision: 1, catalog_revision: catalogRevision, last_updated: "2026-11-08T00:00:00Z" }, blocks: [block] });
}
/** The saved parent IDs of a specialist. */
export const savedParents = (state: WireState, id: string) => [...((state.configs[id] as { parent_ids?: string[] }).parent_ids ?? [])];

type ScopeRef = { provider?: string; scope_type: string; scope_id: string };
/** A ScopedResourceBinding for a specialist, as `effective-config` lists it. */
export function subAgentBinding(scope: ScopeRef, resourceId: string, action: "add" | "remove" | "override", document: Record<string, unknown>) {
  return { id: `binding-${scope.scope_id}-${resourceId}`, provider: scope.provider ?? "standalone", scope_type: scope.scope_type, scope_id: scope.scope_id, resource_type: "sub_agent", resource_id: resourceId, binding_action: action, binding_document: document, inheritance_policy: "inherit", included_external_scope_ids: [], excluded_external_scope_ids: [], created_at: null, updated_at: null };
}
/** Marks a specialist as created at a scope, which is what makes it editable there. */
export function seedOwnership(state: WireState, id: string, scope: ScopeRef) {
  state.effective.resource_bindings.push(subAgentBinding(scope, id, "override", { scoped_creation: true, scoped_creation_scope_type: scope.scope_type, scoped_creation_scope_id: scope.scope_id }));
}
/** Scoped availability saved at a scope: an add binding for on, a remove binding for off. */
export function seedAvailability(state: WireState, id: string, scope: ScopeRef, enabled: boolean) {
  state.effective.resource_bindings.push(subAgentBinding(scope, id, enabled ? "add" : "remove", { enabled }));
}
/** The saved sub-agent bindings for one agent at one scope. */
export const savedBindings = (state: WireState, id: string, scopeId: string) => state.effective.resource_bindings.filter(item => item.resource_type === "sub_agent" && item.resource_id === id && item.scope_id === scopeId);

/** Every agent that can hand work to `id`, directly or through other agents. */
function ancestors(state: WireState, id: string, seen = new Set<string>()): Set<string> {
  for (const parent of (state.configs[id] as { parent_ids?: string[] } | undefined)?.parent_ids ?? []) if (!seen.has(parent)) { seen.add(parent);ancestors(state, parent, seen); }
  return seen;
}

export const relationshipsDomain: WireDomain = {
  name: "relationships",
  handle(request) {
    const { path, method, body, state } = request;
    if (path === "/api/v1/admin/scopes/resource-bindings" && method === "DELETE") {
      const query = request.url.searchParams;
      const index = state.effective.resource_bindings.findIndex(item =>
        item.provider === query.get('provider_id') && item.scope_type === query.get('scope_type') &&
        item.scope_id === query.get('scope_id') && item.resource_type === query.get('resource_type') &&
        item.resource_id === query.get('resource_id'));
      if (index >= 0 && request.writesEnabled) state.effective.resource_bindings.splice(index, 1);
      return request.reply({ deleted: index >= 0 });
    }
    if (path === "/api/v1/admin/scopes/resource-bindings" && method === "PUT") {
      // ScopedResourceBinding. Core keeps one binding per provider, scope and resource.
      const same = (item: Record<string, unknown>) => item.provider === body.provider_id && item.scope_type === body.scope_type && item.scope_id === body.scope_id && item.resource_type === body.resource_type && item.resource_id === body.resource_id;
      const entry = { id: `binding-${String(body.scope_id)}-${String(body.resource_id)}`, provider: body.provider_id, scope_type: body.scope_type, scope_id: body.scope_id, resource_type: body.resource_type, resource_id: body.resource_id, binding_action: body.binding_action, binding_document: body.binding_document ?? {}, inheritance_policy: "inherit", included_external_scope_ids: [], excluded_external_scope_ids: [], created_at: null, updated_at: null };
      if (request.writesEnabled) {
        const index = state.effective.resource_bindings.findIndex(same);
        if (index >= 0) state.effective.resource_bindings[index] = entry;else state.effective.resource_bindings.push(entry);
      }
      return request.reply(entry);
    }
    // Core answers `GET /agent/{id}/config` for any agent by its own ID, a specialist included, with the root
    // shape (app/endpoints/management.py get_agent_config: AgentConfigResponse has no parent_ids or
    // require_approval). The foundation's resolver does not address a specialist that way, so it is answered here.
    const own = /^\/api\/v1\/agent\/([^/]+)\/config$/.exec(path);
    if (own && method === "GET" && !request.target && state.parents.has(own[1]) && own[1] in state.configs) {
      const { parent_ids: _parents, require_approval: _approval, ...rest } = state.configs[own[1]] as Record<string, unknown>;
      return request.reply({ ...rest, icon_color: null, additional_context: null, mention_type_keys: null });
    }
    // The same holds for its saved prompt and its tools: Core finds the agent by its own ID alone
    // (app/endpoints/prompts.py get_prompt_configuration and get_prompt_blocks, app/endpoints/management.py
    // list_tools: each is `get_agent_by_id(id)`, with no parent in the address). They are answered as the
    // domains that own those reads answer them for an agent addressed by its own ID.
    const read = /^\/api\/v1\/agent\/([^/]+)(\/prompts\/config|\/prompts\/blocks|\/tools)$/.exec(path);
    if (read && method === "GET" && !request.target && state.parents.has(read[1]) && read[1] in state.configs) {
      const byOwnId = { ...request, target: { id: read[1], root: read[1], sub: false, base: `/api/v1/agent/${read[1]}`, rest: read[2] } };
      return (read[2] === "/tools" ? resourcesDomain : instructionsDomain).handle!(byOwnId);
    }
    // A first parent for an agent that has none (it lost its last one when that agent was deleted, or was
    // never given one). Core's update_sub_agent takes it at the new parent's address when that parent is in
    // the set (framework/services/subagent_service.py, `attaching_route_parent`); otherwise the agent is not
    // found under that parent. In Core's order: request validation, the agent, the parent, the relationship,
    // MainAgent, then the parent rules of `patch` below. Afterwards it is a specialist addressed under that parent.
    const attach = /^\/api\/v1\/agent\/([^/]+)\/subagents\/([^/]+)$/.exec(path);
    if (attach && method === "PATCH" && !request.target && "parent_ids" in body && !state.parents.has(attach[2])) {
      const [, parent, id] = attach, ids = body.parent_ids, exists = (agent: string) => state.roots.some(item => item.id === agent) || agent in state.configs;
      const target = { id, root: parent, sub: true, base: path, rest: "" };
      const shape = Array.isArray(ids) && ids.every(item => typeof item === "string") && new Set(ids).size === ids.length && ids.length > 0;
      if (!shape) return relationshipsDomain.patch!({ request, target, fields: body, mode: "record" });
      if (!exists(id)) return request.fail(404, "Sub-agent not found");
      if (!exists(parent)) return request.fail(404, `Parent agent '${parent}' not found`);
      if (!(ids as string[]).includes(parent)) return request.fail(404, `Sub-agent '${id}' is not assigned to parent agent '${parent}'`);
      const listed = state.roots.find(agent => agent.id === id);
      if (listed?.name === "MainAgent") return request.fail(403, "Cannot change MainAgent parent assignments");
      const refused = relationshipsDomain.patch!({ request, target, fields: body, mode: "record" });
      if (refused) return refused;
      const row = state.subs.find(agent => agent.id === id) ?? { ...subRow(), id, name: listed?.name ?? id, label: listed?.display_name ?? id, display_name: listed?.display_name ?? id, description: listed?.description ?? "", is_system_agent: listed?.is_system ?? false };
      if (request.writesEnabled) {
        // Under a parent Core answers the specialist shapes (SubAgentConfigResponse has parent_ids and require_approval).
        const { icon_color: _color, additional_context: _context, mention_type_keys: _mentions, ...rest } = state.configs[id] as Record<string, unknown>;
        state.configs[id] = { ...rest, require_approval: false, parent_ids: [...ids as string[]] } as never;
        state.parents.set(id, parent);
        if (!state.subs.some(agent => agent.id === id)) state.subs.push(row);
      }
      return request.reply(row);
    }
    return undefined;
  },
  patch({ request, target, fields }) {
    if (!("parent_ids" in fields) || !target.sub) return undefined;
    const ids = fields.parent_ids, { state } = request;
    /** Request validation (pydantic) answers 422 with `detail` as a list of problems, not a string. */
    const invalid = (msg: string) => request.reply({ detail: [{ type: "value_error", loc: ["body", "parent_ids"], msg: `Value error, ${msg}`, input: ids, ctx: { error: {} } }] }, 422);
    if (!Array.isArray(ids) || ids.some(id => typeof id !== "string")) return invalid("'parent_ids' cannot be null; omit it or send a list");
    if (new Set(ids).size !== ids.length) return invalid("'parent_ids' cannot contain duplicate values");
    if (ids.includes(target.id)) return request.fail(409, "A sub-agent cannot be its own parent");
    const missing = ids.filter(id => !state.roots.some(agent => agent.id === id) && !(id in state.configs));
    if (missing.length) return request.fail(404, `Parent agents not found: ${missing.join(", ")}`);
    const cyclic = ids.find(id => ancestors(state, id).has(target.id));
    if (cyclic) return request.fail(409, `Parent agent '${cyclic}' would create a relationship cycle`);
    // The path-parent rule (app/endpoints/subagents.py, update_sub_agent): a specialist resolves only
    // under a current parent. A set that drops the parent in the request path, while another stays,
    // is committed, and then Core cannot find the relationship on that path: it answers 404 to a
    // write it applied. From then on the specialist is addressed under a remaining parent.
    if (!ids.length) {
      if (request.writesEnabled) state.parents.delete(target.id);
    } else if (!ids.includes(target.root)) {
      if (request.writesEnabled) { (state.configs[target.id] as { parent_ids?: string[] }).parent_ids = [...ids];state.parents.set(target.id, ids[0]); }
      return request.fail(404, "Sub-agent relationship not found");
    } else if (request.writesEnabled) state.parents.set(target.id, target.root);
    return undefined;
  },
};
