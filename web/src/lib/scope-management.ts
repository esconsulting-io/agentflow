import { z } from "zod";
import type { ScopeProvider, ScopeRef } from "./responses/resources/admin_scopes.ts";

const operation = z.enum(["create", "rename", "grant", "revoke", "list_grants"]);
const operations = z.array(operation).refine(items => new Set(items).size === items.length);
const text = z.string().min(1).refine(value => value === value.trim());
const support = z.object({
  provider_id: text, operations, by_level: z.record(text, operations),
});
type Operation = z.infer<typeof operation>;
export type Permissions = Map<string, Operation[]>;
const ref = z.object({ provider: text, scope_type: text, scope_id: text });
const result = z.object({ tenant_name: text, path: z.array(ref).min(1) });
const saved = result.extend({ name: text, revision: z.int().nonnegative() });
const access = result.extend({ subject: text, direct: z.boolean() });
const listed = access.extend({ inherited_from: z.array(ref).max(100), truncated: z.boolean() });
export type GrantLookup = z.infer<typeof listed>;
const changed = access.extend({ changed: z.boolean() });
export const matchesRef = (a: ScopeRef, b: ScopeRef) =>
  a.provider === b.provider && a.scope_type === b.scope_type && a.scope_id === b.scope_id;

export class ManagementFailure extends Error {
  readonly outcome: "conflict" | "refused" | "not-started" | "unconfirmed";
  constructor(outcome: ManagementFailure["outcome"], message: string) {
    super(message);
    this.outcome = outcome;
  }
}

function rejection(status: number, body: unknown) {
  const error = z.object({ code: z.string(), details: z.unknown().optional() }).safeParse(body).data;
  if (status === 409) return new ManagementFailure("conflict", "That name is taken or the scope changed. Reload saved scopes before trying again.");
  if (status === 503 && error?.code === "scope_write_not_started") {
    return new ManagementFailure("not-started", "The change was not started. You can safely try again.");
  }
  if ([400, 401, 403, 404, 422].includes(status)) {
    return new ManagementFailure("refused", "The change was refused. Check your permissions and the details you entered.");
  }
  const id = status === 502 && error?.code === "scope_write_unconfirmed"
    ? z.object({ operation_id: text }).safeParse(error.details).data?.operation_id : undefined;
  return new ManagementFailure("unconfirmed", "The change could not be confirmed." +
    (id ? " Operation ID " + id + "." : "") + " Check saved state before trying again.");
}

type Send = (path: string, signal: AbortSignal, init: RequestInit, refresh: boolean) => Promise<Response>;
export function createManagement(send: Send, tenant?: string) {
  const base = "/admin/scopes/management";
  const headers = new Headers();
  if (tenant) headers.set("x-agentflow-tenant", tenant);
  async function post(action: string, body: object, path: ScopeRef[], signal: AbortSignal) {
    const write = action !== "/grants/list";
    const requestHeaders = new Headers(headers);
    requestHeaders.set("Content-Type", "application/json");
    const response = await send(base + action, signal, {
      method: "POST", headers: requestHeaders, body: JSON.stringify(body),
    }, false);
    const data: unknown = await response.json().catch(() => null);
    signal.throwIfAborted();
    if (!response.ok) {
      if (write) throw rejection(response.status, data);
      throw new Error(response.status === 403 ? "Access lookup was refused." : "Couldn’t check access. Try again.");
    }
    const reply = result.parse(data);
    if (tenant && reply.tenant_name !== tenant || reply.path.length !== path.length + Number(action === "/create") ||
        path.some((item, index) => !matchesRef(item, reply.path[index]))) throw new Error("Invalid scope response.");
    return data;
  }
  return {
    async support(provider: ScopeProvider, signal: AbortSignal): Promise<Permissions | null> {
      const response = await send(base + "?" + new URLSearchParams({ provider_id: provider.provider_id }), signal, { headers }, true);
      const body = await response.json().catch(() => null);
      signal.throwIfAborted();
      if (response.status === 404 && (body?.code === undefined || body.code === "not_found") &&
          (body?.detail === "Not Found" || body?.message === "Not Found") &&
          (body.detail === undefined || body.detail === "Not Found") && (body.message === undefined || body.message === "Not Found")) return null;
      if (!response.ok) throw new Error("Couldn’t load scope management.");
      const data = support.parse(body);
      const levels = new Map(provider.levels.map(level => [level.id, level]));
      const permissions: Permissions = new Map();
      if (data.provider_id !== provider.provider_id ||
          Object.keys(data.by_level).length !== (data.operations.length ? levels.size : 0)) throw new Error("Invalid management directory.");
      for (const [id, actions] of Object.entries(data.by_level)) {
        const level = levels.get(id);
        if (!level || actions.some(action => !data.operations.includes(action) ||
            (action === "create" || action === "rename" ? level.can_create : level.can_grant) !== true)) {
          throw new Error("Inconsistent management permissions.");
        }
        permissions.set(id, actions);
      }
      return permissions;
    },
    async create(provider_id: string, level: string, name: string, parent_path: ScopeRef[], signal: AbortSignal) {
      const data = saved.parse(await post("/create", { provider_id, level, name, parent_path }, parent_path, signal));
      const leaf = data.path.at(-1)!;
      if (data.name !== name || leaf.provider !== provider_id || leaf.scope_type !== level) throw new Error("Invalid created scope.");
      return leaf.scope_id;
    },
    async rename(path: ScopeRef[], name: string, revision: number, signal: AbortSignal) {
      const data = saved.parse(await post("/rename", { path, name, revision }, path, signal));
      if (data.name !== name || data.revision <= revision) throw new Error("Invalid renamed scope.");
    },
    async lookup(path: ScopeRef[], subject: string, signal: AbortSignal) {
      const data = listed.parse(await post("/grants/list", { path, subject }, path, signal));
      const parents = path.slice(0, -1);
      if (data.subject !== subject || data.inherited_from.some(source => !parents.some(parent => matchesRef(source, parent))) ||
          new Set(data.inherited_from.map(source => source.scope_type)).size !== data.inherited_from.length) {
        throw new Error("Invalid assignments.");
      }
      return data;
    },
    async change(path: ScopeRef[], subject: string, grant: boolean, signal: AbortSignal) {
      const data = changed.parse(await post(grant ? "/grants/grant" : "/grants/revoke", { path, subject }, path, signal));
      if (data.subject !== subject || data.direct !== grant) throw new Error("Invalid grant response.");
    },
  };
}
