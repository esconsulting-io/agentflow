import type { ScopeOption as AdminScopeOption } from "./responses/resources/admin_scopes.ts";
import { createManagement } from "./scope-management.ts";
import { createClient, exchangeRuntimeAuthApiV1AuthRuntimeExchangePost } from "@es-agentflow/sdk";

export const standaloneProvider = "standalone";
export const tenantHeader = "x-agentflow-tenant";
export const isTenantKey = (value: string) => /^[a-z0-9][a-z0-9_-]{0,62}$/.test(value);

export interface TenantOption { tenant: string; role: "admin" | "member" }
export interface ScopeLevel { can_enter: boolean; id: string; label: string; parent_level_id: string | null }
export interface ScopeRef { provider: string; scope_type: string; scope_id: string }
export interface ScopeOption { ref: ScopeRef; display_name: string; disabled: boolean; parent_ref: ScopeRef | null }
export interface ScopeBranch { legacy: boolean; truncated: boolean; levels: ScopeLevel[]; items: ScopeOption[] }
export interface MemberAgent { id: string; name: string }

function createStandaloneRequest(
  endpoint: string,
  getToken: (forceRefresh?: boolean) => Promise<string>,
  fetcher: typeof fetch,
) {
  return async function request(path: string, signal: AbortSignal, init: RequestInit = {}, refreshOnUnauthorized = true) {
    const headers = new Headers(init.headers);
    const send = async (forceRefresh: boolean) => {
      const token = await getToken(forceRefresh);
      signal.throwIfAborted();
      headers.set("Authorization", `Bearer ${token}`);
      headers.set("Accept", "application/json");
      return fetcher(`${endpoint}/api/v1${path}`, { ...init, headers, signal, cache: "no-store", redirect: "error" });
    };
    let response = await send(false);
    if (response.status === 401 && refreshOnUnauthorized) response = await send(true);
    return response;
  };
}

export class AccessFailure extends Error {
  retryAfter: number;
  constructor(message: string, retryAfter = 0) {
    super(message);
    this.retryAfter = retryAfter;
  }
}

const unsupported = "Scope selection is not supported on this site.";
async function read(response: Response, signal: AbortSignal) {
  signal.throwIfAborted();
  const body = await response.json().catch(() => null);
  signal.throwIfAborted();
  if (response.ok && body !== null) return body;
  if (response.status === 501 && body?.code === "discovery_not_supported" ||
      response.status === 404 && (body?.code === undefined || body.code === "not_found") &&
      (body?.detail === "Not Found" || body?.message === "Not Found")) return null;
  if (response.status === 403) throw new AccessFailure("You don’t have access to this workspace. Choose another workspace.");
  if (response.status === 401) throw new AccessFailure("Your session expired. Sign in again.");
  const delay = response.headers.get("Retry-After");
  const seconds = response.status === 503 && delay && /^\d+$/.test(delay) ? Number(delay) : 0;
  throw new AccessFailure("Couldn’t load this workspace." + (seconds ? ` Try again after ${seconds} seconds.` : " Try again."), seconds);
}

type ReadDirectory = (path: string) => Promise<Response>;
export async function discoverTenants(get: ReadDirectory, signal: AbortSignal, fixed?: () => Promise<boolean>) {
  const options: TenantOption[] = [];
  let cursor = 0;
  for (;;) {
    const response = await get(cursor ? `/tenants?cursor=${cursor}` : "/tenants");
    const page = await read(response, signal);
    if (page === null && response.status === 501 && !cursor && fixed && await fixed()) return [];
    const legacy = page === null && !cursor;
    const items = legacy ? await read(await get("/standalone/access/tenants"), signal) : page?.items;
    if (items === null) throw new AccessFailure(unsupported);
    if (!Array.isArray(items) || items.some(item => typeof item?.tenant !== "string" ||
        !isTenantKey(item.tenant) || !["admin", "member"].includes(item.role))) throw new Error("Invalid tenant options.");
    options.push(...items);
    if (legacy || page.next_cursor === null) break;
    if (!items.length || page.next_cursor !== options.length) throw new Error("Invalid tenant cursor.");
    cursor = page.next_cursor;
  }
  if (new Set(options.map(item => item.tenant)).size !== options.length) throw new Error("Duplicate tenant.");
  return options;
}

const legacyIds = ["product", "division", "team"];
export function legacyHierarchy(provider: {provider_id: string; levels: {id: string}[]}) {
  return provider.provider_id === standaloneProvider && provider.levels.length === legacyIds.length &&
    provider.levels.every((level, index) => level.id === legacyIds[index]);
}
export function managementFields(provider: import("./responses/resources/admin_scopes.ts").ScopeProvider) {
  const legacy = legacyHierarchy(provider);
  return provider.levels.map((level, index) => ({
    id: level.id,
    label: legacy ? ["Product", "Division", "Team"][index] : level.label,
    create: legacy && level.can_create !== false,
    grant: legacy && index > 0 && level.can_grant !== false,
  }));
}
export const legacyCopy = {
  choose: "Choose a division or team to see its available agents.",
  empty: "You don’t have any assigned divisions or teams.",
  memory: "Choose a verified product or scope to open your saved memories.",
  wiki: "Use Switch product and scope to select a product or scope for your personal Wiki.",
  switch: "Switch product and scope",
  entry: "Choose a product or scope to open the workspace.",
  select: "Select a product or team.",
};
const exact = (value: unknown) => typeof value === "string" && !!value && value === value.trim();
function parseBranch(body: ScopeBranch, legacy: boolean, parent?: ScopeRef): ScopeBranch {
  const { levels, items } = body;
  if (!Array.isArray(levels) || !levels.length || !Array.isArray(items) ||
      new Set(levels.map(level => level.id)).size !== levels.length ||
      levels.some((level, index) => !exact(level.id) || !exact(level.label) ||
        level.parent_level_id !== (levels[index - 1]?.id ?? null) ||
        (!legacy && typeof level.can_enter !== "boolean")) ||
      (legacy ? !legacyHierarchy({provider_id: standaloneProvider, levels}) :
        typeof body.truncated !== "boolean" || !levels.some(level => level.can_enter))) throw new Error("Invalid scope directory.");
  const index = parent ? levels.findIndex(level => level.id === parent.scope_type) + 1 : 0;
  const provider = legacy ? standaloneProvider : parent?.provider ?? items[0]?.ref.provider;
  if (parent && !index || !levels[index] || items.some(item =>
    !exact(provider) || item.ref.provider !== provider || item.ref.scope_type !== levels[index].id ||
    !exact(item.ref.scope_id) || !exact(item.display_name) || typeof item.disabled !== "boolean" ||
    (parent ? item.parent_ref?.provider !== parent.provider || item.parent_ref.scope_type !== parent.scope_type ||
      item.parent_ref.scope_id !== parent.scope_id : item.parent_ref !== null)) ||
    new Set(items.map(item => item.ref.scope_id)).size !== items.length) throw new Error("Invalid scope options.");
  const rules = levels.map((level, i) => ({id: level.id, label: level.label, parent_level_id: level.parent_level_id,
    can_enter: legacy ? i > 0 : level.can_enter}));
  return {levels: rules, items, legacy, truncated: !legacy && body.truncated};
}

export function createStandaloneAccess(
  endpoint: string,
  getToken: (forceRefresh?: boolean) => Promise<string>,
  listRuntimeAgents: (token: string, signal: AbortSignal) => Promise<MemberAgent[]>,
  fetcher: typeof fetch = fetch,
) {
  const send = createStandaloneRequest(endpoint, getToken, fetcher);
  async function scopes(tenant: string | undefined, signal: AbortSignal, parent?: ScopeRef, root?: ScopeBranch) {
    const query = parent ? `?${new URLSearchParams({ parent_type: parent.scope_type, parent_id: parent.scope_id })}` : "";
    if (tenant !== undefined && !isTenantKey(tenant)) throw new Error("Invalid tenant.");
    const init = tenant ? { headers: { [tenantHeader]: tenant } } : {};
    const page = await read(await send("/scopes" + query, signal, init), signal);
    const legacy = page === null;
    if (legacy && (!tenant || root && !root.legacy)) throw new AccessFailure(unsupported);
    const body = legacy ? await read(await send("/standalone/access/scopes" + query, signal, init), signal) : page;
    if (body === null) throw new AccessFailure(unsupported);
    const branch = parseBranch(body, legacy, parent);
    if (root && (legacy !== root.legacy || JSON.stringify(branch.levels) !== JSON.stringify(root.levels))) {
      throw new Error("Scope directory changed.");
    }
    return branch;
  }
  return {
    scopes,
    async tenants(signal: AbortSignal, onFixed?: (branch: ScopeBranch) => void) {
      return discoverTenants(path => send(path, signal), signal, onFixed && (async () => {
        const page = await read(await send("/scopes", signal), signal);
        if (!page) return false;
        onFixed(parseBranch(page, false));
        return true;
      }));
    },
    async openMemberScope(tenant: string | undefined, choices: ScopeOption[], signal: AbortSignal, branch: ScopeBranch): Promise<MemberAgent[]> {
      const leaf = choices.at(-1);
      if (tenant !== undefined && !isTenantKey(tenant)) throw new Error("Invalid tenant.");
      if (!leaf || leaf.disabled || branch.levels[choices.length - 1]?.can_enter !== true ||
          choices.some((item, index) => item.ref.scope_type !== branch.levels[index]?.id ||
            item.ref.provider !== leaf.ref.provider || !branch.legacy && item.disabled)) {
        throw new Error("Choose an available scope.");
      }
      const client = createClient({ baseUrl: endpoint, fetch: fetcher, cache: "no-store", redirect: "error" });
      const exchange = async (forceRefresh: boolean) => {
        const token = await getToken(forceRefresh);
        signal.throwIfAborted();
        return exchangeRuntimeAuthApiV1AuthRuntimeExchangePost({
          client, signal,
          ...(!branch.legacy ? { body: { scope: { provider: leaf.ref.provider, scopeType: leaf.ref.scope_type, scopeId: leaf.ref.scope_id } } } : {}),
          headers: {
            Accept: "application/json",
            Authorization: `Bearer ${token}`,
            ...(tenant ? { [tenantHeader]: tenant } : {}),
            "x-agentflow-scope-provider": leaf.ref.provider,
            "x-agentflow-scope-type": leaf.ref.scope_type,
            "x-agentflow-scope-id": leaf.ref.scope_id,
          },
        });
      };
      let result = await exchange(false);
      if (result.response?.status === 401) result = await exchange(true);
      signal.throwIfAborted();
      const session = result.data;
      if (!session) {
        if ([400, 403, 404].includes(result.response?.status ?? 0)) {
          throw new AccessFailure("You don’t have access to this scope or it no longer exists. Choose another scope.");
        }
        throw new AccessFailure("Couldn’t load scoped agents. Try again.");
      }
      const path = session.scopedContext?.scopePath;
      if (typeof session.tenant !== "string" || !isTenantKey(session.tenant) || tenant && session.tenant !== tenant || typeof session.accessToken !== "string" || !session.accessToken ||
        !Array.isArray(path) || path.length !== choices.length || choices.some(({ ref }, index) =>
          path[index]?.provider !== ref.provider || path[index]?.scopeType !== ref.scope_type || path[index]?.scopeId !== ref.scope_id)) {
        throw new Error("The workspace response did not match the selection.");
      }
      const agents = await listRuntimeAgents(session.accessToken, signal);
      signal.throwIfAborted();
      return agents;
    },
  };
}

export type StandaloneAccess = ReturnType<typeof createStandaloneAccess>;

export const scopesPath = "/configuration/scopes";
export type AssignableScope = "division" | "team";
export interface ScopeGrant { subject: string; scope_type: AssignableScope; scope_id: string }

export function legacyGrantSource(path: Pick<AdminScopeOption, "ref" | "display_name" | "label">[], grants: ScopeGrant[]) {
  const parent = path.slice(0, -1).reverse().find(item => grants.some(grant =>
    grant.scope_type === item.ref.scope_type && grant.scope_id === item.ref.scope_id));
  return parent?.display_name || parent?.label;
}

export class ScopeAdminError extends Error {
  readonly status: number;

  constructor(status: number) {
    super("The scope request failed.");
    this.status = status;
  }
}

export function createScopeAdmin(
  endpoint: string,
  getToken: (forceRefresh?: boolean) => Promise<string>,
  tenant?: string,
  fetcher: typeof fetch = fetch,
) {
  const send = createStandaloneRequest(endpoint, getToken, fetcher);
  async function request(path: string, signal: AbortSignal, method = "GET", body?: object) {
    const headers = new Headers();
    if (tenant) headers.set(tenantHeader, tenant);
    if (body) headers.set("Content-Type", "application/json");
    const response = await send(`/standalone${path}`, signal, {
      method, headers, body: body ? JSON.stringify(body) : undefined,
    }, method === "GET");
    signal.throwIfAborted();
    if (!response.ok) throw new ScopeAdminError(response.status);
    return response;
  }

  return {
    management: createManagement(send, tenant),
    async createScope(level: string, name: string, parents: ScopeRef[], signal: AbortSignal) {
      if (level !== legacyIds[parents.length]) throw new Error("Unsupported scope.");
      if (!parents.length) return request("/products", signal, "POST", { display_name: name });
      await request("/scopes", signal, "POST", {
        display_name: name, level_id: level, product_id: parents[0].scope_id, parent_id: parents[1]?.scope_id ?? null,
      });
    },
    async grants(subject: string, signal: AbortSignal): Promise<ScopeGrant[]> {
      const query = new URLSearchParams({ subject });
      const response = await request(`/access/scope-grants?${query}`, signal);
      const grants = await response.json();
      signal.throwIfAborted();
      if (!Array.isArray(grants) || grants.some(grant => grant?.subject !== subject ||
        !["division", "team"].includes(grant.scope_type) || typeof grant.scope_id !== "string" || !grant.scope_id)) {
        throw new Error("Invalid scope assignments.");
      }
      return grants;
    },
    async changeGrant(grant: ScopeGrant, enabled: boolean, signal: AbortSignal) {
      await request("/access/scope-grants", signal, enabled ? "PUT" : "DELETE", grant);
    },
  };
}

export type ScopeAdmin = ReturnType<typeof createScopeAdmin>;
