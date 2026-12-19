import { getSettingsApiV1SettingsGet, type AuthStrategy } from '@es-agentflow/sdk';
import { scopedCoreSession } from './scoped-core-session.ts';
import type { WorkspaceSession } from './core-session.ts';
import type { ScopeProvider } from "./responses/resources/admin_scopes.ts";
import { createSdkTenantAccess } from "./sdk-tenant-access.ts";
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
const sessions = new WeakMap<AuthStrategy, { tenant: string; endpoint: string }>();

export async function authorizeHostedTenant(client: WorkspaceSession, tenant: string) {
  sessions.delete(client.auth);
  if (!/^[a-z0-9][a-z0-9_-]{0,62}$/.test(tenant) ||
      new Headers(client.transport.extra_headers).get("x-agentflow-tenant") !== tenant ||
      !/^Bearer \S+$/i.test(new Headers(await client.auth.headers()).get("authorization") ?? "")) {
    throw new Error("An authenticated fixed-tenant session is required.");
  }
  const access = createSdkTenantAccess({ client });
  try {
    const tenants = await access.list(new AbortController().signal);
    if (!tenants.some(value => value.tenant === tenant && value.role === "admin")) {
      throw new Error("This site requires tenant-wide administrative access.");
    }
    const request = scopedCoreSession(client, null)(new AbortController().signal);
    const { data: identity } = await getSettingsApiV1SettingsGet(request());
    if (!identity || typeof identity !== 'object' || !('tenant_name' in identity) || !('user_id' in identity) || identity.tenant_name !== tenant || typeof identity.user_id !== "string" || !identity.user_id) {
      throw new Error("The site's tenant identity could not be verified.");
    }
    sessions.set(client.auth, { tenant, endpoint: client.endpoint });
  } finally { access.clear(); }
}

export function hostedTenantContext(client: WorkspaceSession): WorkspaceContext | null {
  const binding = sessions.get(client.auth);
  return binding && binding.endpoint === client.endpoint &&
    new Headers(client.transport.extra_headers).get("x-agentflow-tenant") === binding.tenant ? context : null;
}

export function hostedTenantDirectory(client: WorkspaceSession): ScopeDirectory | null {
  return hostedTenantContext(client) ? directory : null;
}
