// Synthetic Core wire handlers: agent records, saved config and display name. Owner: P08, then P02 (see docs/workflows/scenes/README.md).
// Shapes must follow the installed SDK 2.2.23 parsers; never invent a response shape.
import type { WireDomain } from "./types.ts";
import { rootId } from "./state.ts";
import { modelInfo } from "./create.ts";

/**
 * Core's MemoryPolicy defaults (framework/models/memory_policy.py in the Core checkout of 2026-09-02).
 * Both update paths dump the request with `exclude_none`, and the request types `memory_policy` as a
 * complete MemoryPolicy, so a PATCH replaces the saved policy and every key it leaves out takes
 * these defaults. It is not a merge: a two-key patch resets the other six.
 */
export const coreMemoryPolicyDefaults = { archival_auto_recall: false, conversation_auto_recall: false, min_score: 0.25, archival_limit: 10, conversation_limit: 1, conversation_max_chars: 3000, include_user_core: true, include_agent_core: true } as const;

/** A runtime model (ModelInfo) with the capabilities model and reasoning choices depend on. */
export function runtimeModel(id: string, options: { name?: string; efforts?: string[] | null; sampling?: string[]; available?: boolean; providerAccessible?: boolean | null } = {}) {
  const base = modelInfo(id, { name: options.name, available: options.available, providerAccessible: options.providerAccessible });
  return { ...base, supported_reasoning_efforts: options.efforts ?? null, capabilities: { ...base.capabilities, supports_reasoning: Boolean(options.efforts?.length), supported_sampling_parameters: options.sampling ?? [] } };
}
export const configDomain: WireDomain = {
  name: "config",
  handle(request) {
    const { path, method, body, state, target } = request;
    const display = /^\/api\/v1\/tenant\/agents\/([^/]+)\/display-name$/.exec(path);
    if (display && method === "PUT") {
      const id = display[1], sub = state.subs.find(agent => agent.id === id);
      const record = sub ?? state.roots.find(agent => agent.id === id);
      if (!record) return undefined;
      const fallback = sub ? sub.label : id === rootId ? "SDK Coordinator" : record.name;
      if (request.writesEnabled) record.display_name = String(body.display_name);
      return request.reply({ id, name: record.name, default_display_name: fallback, override_display_name: record.display_name });
    }
    if (!target) return undefined;
    /** After an accepted PATCH: Core's whole-policy replacement, and the visible name of an agent with no label or override. */
    const settle = (before: { name: string } | undefined) => {
      if (!request.writesEnabled) return;
      const saved = state.configs[target.id] as Record<string, unknown>;
      if (body.memory_policy && typeof body.memory_policy === "object") saved.memory_policy = { ...coreMemoryPolicyDefaults, ...body.memory_policy as object };
      const row = state.subs.find(agent => agent.id === target.id);
      // With no label and no override, the display name is the internal name, so it follows a rename.
      if (row && before && typeof body.name === "string" && !row.label && row.display_name === before.name) row.display_name = body.name;
    };
    const named = () => { const row = state.subs.find(agent => agent.id === target.id);return row ? { name: row.name } : undefined; };
    if (target.rest === "" && target.sub && (method === "GET" || method === "PATCH")) {
      if (method === "PATCH") { const before = named(), rejected = request.applyPatch(target, "record");if (rejected) return rejected;settle(before); }
      return request.reply(state.subs.find(agent => agent.id === target.id));
    }
    // Every method except DELETE answers the root record, as the fixture always has.
    if (target.rest === "" && !target.sub && method !== "DELETE") return request.reply(state.roots.find(agent => agent.id === target.id));
    if (target.rest === "/config" && (method === "GET" || method === "PATCH")) {
      if (method === "PATCH") { const before = named(), rejected = request.applyPatch(target, "config");if (rejected) return rejected;settle(before); }
      const saved = state.configs[target.id] as Record<string, unknown>;
      if (target.sub) {
        const { icon_color: _color, additional_context: _context, mention_type_keys: _mentions, ...rest } = saved;
        return request.reply({ ...rest, parent_ids: saved.parent_ids ?? [], require_approval: saved.require_approval ?? false });
      }
      if (state.subs.some(agent => agent.id === target.id)) {
        const { parent_ids: _parents, require_approval: _approval, ...rest } = saved;
        return request.reply({ ...rest, icon_color: null, additional_context: null, mention_type_keys: null });
      }
      return request.reply(saved);
    }
    return undefined;
  },
};
