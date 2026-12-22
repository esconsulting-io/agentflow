// Shapes must follow the installed SDK 2.2.23 parsers; never invent a response shape.
import type { WireDomain, WireRequest } from "./types.ts";
import type { WireState } from "./state.ts";
import { knowledgeBaseVisible } from "./knowledge-bases.ts";

const approvals = new WeakMap<WireState, Map<string, boolean>>();
/** Per-tool approval of a main agent, keyed `${agentId}:${toolId}`. Seed it from a spec's `prepare`. */
export function toolApprovals(state: WireState) {
  if (!approvals.has(state)) approvals.set(state, new Map());
  return approvals.get(state)!;
}
const paging = new WeakMap<WireState, { ignoreCursor?: boolean; cap?: number }>();
export function knowledgeBasePaging(state: WireState) {
  if (!paging.has(state)) paging.set(state, {});
  return paging.get(state)!;
}
export function knowledgeBasePageReply(request: WireRequest, rows: unknown[]): Response {
  const query = request.url.searchParams, mode = knowledgeBasePaging(request.state);
  if (Number(query.get("offset") ?? 0) !== 0) return Response.json({ detail: [{ type: "less_than_equal", loc: ["query", "offset"], msg: "Input should be less than or equal to 0" }] }, { status: 422 });
  const start = mode.ignoreCursor ? 0 : Number(query.get("cursor")?.replace("after-", "") ?? 0);
  const end = start + Math.min(Number(query.get("limit") ?? 100), mode.cap ?? Infinity), response = request.reply(rows.slice(start, end));
  if (end < rows.length) response.headers.set("X-Next-Cursor", `after-${end}`);
  return response;
}
// Core leaves out disabled and scope-unavailable records unless the request asks for them, and pages knowledge bases.
// The handlers honour the same query parameters the SDK sends, so a read that forgets one loses rows here too.
const usable = (item: Record<string, unknown>) => item.enabled !== false && item.available !== false;
const idFields = ["tool_ids", "knowledge_base_ids", "skill_ids", "artifact_type_ids", "guardrail_ids"];

export const resourcesDomain: WireDomain = {
  name: "resources",
  handle(request) {
    const { path, method, state, target, agent, url } = request;
    const asked = (name: string) => url.searchParams.get(name) === "true";
    // Tools assigned to a main agent (SDK `agents.tools.list`), each with its approval on that agent.
    if (target && !target.sub && target.rest === "/tools" && method === "GET") {
      const ids = state.configs[target.id].tool_ids as string[];
      return request.reply(state.catalogs.tools.filter(tool => ids.includes(tool.id) && (asked("include_unavailable") || tool.enabled !== false)).map(tool => ({ ...tool, approval_required: toolApprovals(state).get(`${target.id}:${tool.id}`) ?? false })));
    }

    const approval = target && !target.sub && method === "PUT" ? /^\/tools\/([^/]+)\/approval$/.exec(target.rest) : null;
    if (target && approval) {
      const tool = decodeURIComponent(approval[1]);
      if (!(state.configs[target.id].tool_ids as string[]).includes(tool)) return request.fail(404, "Tool is not assigned to this agent");
      if (typeof request.body.enabled !== "boolean") return request.fail(422, "enabled must be a boolean");
      if (request.writesEnabled) toolApprovals(state).set(`${target.id}:${tool}`, request.body.enabled);
      return request.reply({ approval_required: request.body.enabled });
    }
    // SDK `agents.guardrails.assign` / `detach`: PUT or DELETE /agents/{id}/guardrails/{guardrail} answers { message }.
    const guardrail = agent && (method === "PUT" || method === "DELETE") ? /^\/guardrails\/([^/]+)$/.exec(agent.rest) : null;
    if (agent && guardrail) {
      const id = decodeURIComponent(guardrail[1]), saved = state.configs[agent.id] as Record<string, unknown>, ids = saved.guardrail_ids as string[];
      if (method === "PUT" && !state.catalogs.guardrails.some(item => item.id === id)) return request.fail(404, "Guardrail not found");
      if (request.writesEnabled) {
        saved.guardrail_ids = method === "PUT" ? [...new Set([...ids, id])] : ids.filter(item => item !== id);
        const row = state.subs.find(sub => sub.id === agent.id) as Record<string, unknown> | undefined;
        if (row) row.guardrail_ids = structuredClone(saved.guardrail_ids);
      }
      return request.reply({ message: method === "PUT" ? "Guardrail assigned" : "Guardrail detached" });
    }
    if (method !== "GET") return undefined;
    if (path === "/api/v1/agent/tools/catalog") return request.reply(asked("include_unavailable") ? state.catalogs.tools : state.catalogs.tools.filter(usable));
    if (path === "/api/v1/skills") return request.reply(asked("include_unavailable") ? state.catalogs.skills : state.catalogs.skills.filter(usable));
    if (path === "/api/v1/artifact-types") return request.reply(asked("include_unavailable") ? state.catalogs.artifactTypes : state.catalogs.artifactTypes.filter(usable));
    if (path === "/api/v1/knowledge-bases") {
      const listed = state.catalogs.knowledgeBases.filter(row => knowledgeBaseVisible(state, request.call, row));
      const rows = asked("include_unavailable") ? listed : listed.filter(usable);
      return knowledgeBasePageReply(request, rows);
    }
    if (path === "/api/v1/tenant/guardrails") return request.reply({ guardrails: state.catalogs.guardrails });
    return undefined;
  },
  // An assignment field must be a list of ID strings. An ID the catalog no longer lists is accepted: Core keeps it.
  patch(change) {
    for (const field of idFields) {
      const value = change.fields[field];
      if (value !== undefined && !(Array.isArray(value) && value.every(item => typeof item === "string"))) return change.request.fail(422, `${field} must be a list of IDs`);
    }
    return undefined;
  },
};
