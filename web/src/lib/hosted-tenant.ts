import { getSettingsApiV1SettingsGet, listScopeProvidersApiV1AdminScopesProvidersGet, type AuthStrategy } from '@es-agentflow/sdk';
import { AgentFlowError } from './responses/errors.ts';
import { scopedCoreSession } from './scoped-core-session.ts';
import type { coreSession, WorkspaceSession } from './core-session.ts';
import type { ScopeProvider } from "./responses/resources/admin_scopes.ts";
import type { ScopeDirectory, WorkspaceContext } from "./workspace-scope.ts";

const provider: ScopeProvider = {
  id: "standalone", provider_id: "standalone", label: "Site", display_name: "Site",
  description: null, levels: [], metadata: {},
};
const context: WorkspaceContext = { provider, path: null, singleTenant: true };
const directory: ScopeDirectory = {
  async providers(signal) { signal.throwIfAborted(); return [provider]; },
  async options(_provider, _index, _parents, signal) { signal.throwIfAborted(); return []; },
  async resolve(selected, target, signal) {
    signal.throwIfAborted();
    if (selected.provider_id !== provider.provider_id || target !== null) throw new Error("This site has no scope selection.");
    return context;
  },
};
const sessions = new WeakMap<AuthStrategy, { tenant: string | null; endpoint: string }>();

export function tenantAdminRequired(error: unknown): boolean {
  return error instanceof AgentFlowError && error.status_code === 403 && error.code === "tenant_admin_required";
}

export async function readTenantAdmin(request: ReturnType<ReturnType<typeof coreSession>>): Promise<boolean> {
  try {
    const { data } = await listScopeProvidersApiV1AdminScopesProvidersGet(request);
    if (!Array.isArray(data?.providers)) throw new Error("Tenant access could not be verified.");
    return true;
  } catch (error) {
    if ((error as { status_code?: number } | null)?.status_code === 403) return false;
    throw error;
  }
}

async function readTenantName(request: ReturnType<ReturnType<typeof coreSession>>): Promise<string> {
  const { data: identity } = await getSettingsApiV1SettingsGet(request);
  if (!identity || typeof identity !== "object" || !("tenant_name" in identity) || !("user_id" in identity) ||
      typeof identity.tenant_name !== "string" || !identity.tenant_name || typeof identity.user_id !== "string" || !identity.user_id) {
    throw new Error("The tenant identity could not be verified.");
  }
  return identity.tenant_name;
}

export async function authorizeHostedTenant(client: WorkspaceSession, tenant: string): Promise<"admin" | "member"> {
  sessions.delete(client.auth);
  if (!/^[a-z0-9][a-z0-9_-]{0,62}$/.test(tenant) ||
      new Headers(client.transport.extra_headers).get("x-agentflow-tenant") !== tenant ||
      !/^Bearer \S+$/i.test(new Headers(await client.auth.headers()).get("authorization") ?? "")) {
    throw new Error("An authenticated fixed-tenant session is required.");
  }
  const request = scopedCoreSession(client, null)(new AbortController().signal);
  if (await readTenantName(request()) !== tenant) throw new Error("The site's tenant identity could not be verified.");
  try {
    if (!Array.isArray((await listScopeProvidersApiV1AdminScopesProvidersGet(request())).data?.providers)) throw new Error("Tenant access could not be verified.");
  } catch (error) {
    if (tenantAdminRequired(error)) return "member";
    throw error;
  }
  sessions.set(client.auth, { tenant, endpoint: client.endpoint });
  return "admin";
}

export async function openTokenTenant(client: WorkspaceSession, providers: readonly ScopeProvider[], signal: AbortSignal): Promise<WorkspaceContext | null> {
  if (providers.length || new Headers(client.transport.extra_headers).has("x-agentflow-tenant")) return null;
  await readTenantName(scopedCoreSession(client, null)(signal)());
  signal.throwIfAborted();
  sessions.set(client.auth, { tenant: null, endpoint: client.endpoint });
  return context;
}

export function hostedTenantContext(client: WorkspaceSession): WorkspaceContext | null {
  const binding = sessions.get(client.auth);
  return binding && binding.endpoint === client.endpoint &&
    new Headers(client.transport.extra_headers).get("x-agentflow-tenant") === binding.tenant ? context : null;
}

export function hostedTenantDirectory(client: WorkspaceSession): ScopeDirectory | null {
  return hostedTenantContext(client) ? directory : null;
}
