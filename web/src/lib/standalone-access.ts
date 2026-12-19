import { createClient, exchangeRuntimeAuthApiV1AuthRuntimeExchangePost } from "@es-agentflow/sdk";

export const standaloneProvider = "standalone";
export const tenantHeader = "x-agentflow-tenant";
export const isTenantKey = (value: string) => /^[a-z0-9][a-z0-9_-]{0,62}$/.test(value);

export interface TenantOption { tenant: string; role: "admin" | "member" }
export interface ScopeLevel { id: string; label: string; parent_level_id: string | null }
export interface ScopeRef { provider: string; scope_type: string; scope_id: string }
export interface ScopeOption { ref: ScopeRef; display_name: string; disabled: boolean; parent_ref: ScopeRef | null }
export interface ScopeBranch { levels: ScopeLevel[]; items: ScopeOption[] }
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

export function createStandaloneAccess(
  endpoint: string,
  getToken: (forceRefresh?: boolean) => Promise<string>,
  listRuntimeAgents: (token: string, signal: AbortSignal) => Promise<MemberAgent[]>,
  fetcher: typeof fetch = fetch,
) {
  const send = createStandaloneRequest(endpoint, getToken, fetcher);
  async function request(path: string, signal: AbortSignal, init: RequestInit = {}) {
    const response = await send(path, signal, init);
    if (!response.ok) throw new Error("Workspace access could not be verified.");
    const body = await response.json();
    signal.throwIfAborted();
    return body;
  }

  return {
    async tenants(signal: AbortSignal): Promise<TenantOption[]> {
      const options = await request("/standalone/access/tenants", signal);
      if (!Array.isArray(options) || options.some(item =>
        typeof item?.tenant !== "string" || !isTenantKey(item.tenant) || !["admin", "member"].includes(item.role)
      ) || new Set(options.map(item => item.tenant)).size !== options.length) {
        throw new Error("Invalid tenant options.");
      }
      return options;
    },
    async scopes(tenant: string, signal: AbortSignal, parent?: ScopeRef): Promise<ScopeBranch> {
      const query = parent ? `?${new URLSearchParams({ parent_type: parent.scope_type, parent_id: parent.scope_id })}` : "";
      const { levels, items } = await request(`/standalone/access/scopes${query}`, signal, {
        headers: { [tenantHeader]: tenant },
      });
      if (!Array.isArray(levels) || levels.map(level => level?.id).join("/") !== "product/division/team" ||
          levels.some((level, index) => typeof level.label !== "string" ||
            level.parent_level_id !== (levels[index - 1]?.id ?? null)) || !Array.isArray(items)) {
        throw new Error("Invalid scope directory.");
      }
      const expectedType = parent ? levels[levels.findIndex(level => level.id === parent.scope_type) + 1]?.id : "product";
      if (items.some(item => item?.ref?.provider !== standaloneProvider || item.ref.scope_type !== expectedType ||
        typeof item.ref.scope_id !== "string" || !item.ref.scope_id || typeof item.display_name !== "string" ||
        typeof item.disabled !== "boolean" || (parent ? item.parent_ref?.provider !== standaloneProvider ||
          item.parent_ref?.scope_type !== parent.scope_type || item.parent_ref?.scope_id !== parent.scope_id : item.parent_ref !== null)) ||
        new Set(items.map(item => item.ref.scope_id)).size !== items.length) {
        throw new Error("Invalid scope options.");
      }
      return { levels, items };
    },
    async openMemberScope(tenant: string, choices: ScopeOption[], signal: AbortSignal): Promise<MemberAgent[]> {
      const leaf = choices.at(-1);
      if (!leaf || leaf.disabled || !["division", "team"].includes(leaf.ref.scope_type)) {
        throw new Error("Choose a division or team.");
      }
      const client = createClient({ baseUrl: endpoint, fetch: fetcher, cache: "no-store", redirect: "error" });
      const exchange = async (forceRefresh: boolean) => {
        const token = await getToken(forceRefresh);
        signal.throwIfAborted();
        return exchangeRuntimeAuthApiV1AuthRuntimeExchangePost({
          client, signal,
          headers: {
            Accept: "application/json",
            Authorization: `Bearer ${token}`,
            [tenantHeader]: tenant,
            "x-agentflow-scope-provider": standaloneProvider,
            "x-agentflow-scope-type": leaf.ref.scope_type,
            "x-agentflow-scope-id": leaf.ref.scope_id,
          },
        });
      };
      let result = await exchange(false);
      if (result.response?.status === 401) result = await exchange(true);
      signal.throwIfAborted();
      const session = result.data;
      if (!session) throw new Error("Workspace access could not be verified.");
      const path = session.scopedContext?.scopePath;
      if (session.tenant !== tenant || typeof session.accessToken !== "string" || !session.accessToken ||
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
    async createProduct(name: string, signal: AbortSignal) {
      await request("/products", signal, "POST", { display_name: name });
    },
    async createScope(level: AssignableScope, name: string, productId: string, parentId: string | null, signal: AbortSignal) {
      await request("/scopes", signal, "POST", {
        display_name: name, level_id: level, product_id: productId, parent_id: parentId,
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
