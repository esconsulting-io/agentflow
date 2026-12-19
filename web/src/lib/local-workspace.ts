import { workspaceSession, type WorkspaceSession } from './core-session.ts';
import type { ScopeProvider } from "./responses/resources/admin_scopes.ts";
import type { AuthenticatedWorkspace, RuntimeConfig } from "./types";
import { createSdkScopeDirectory, type ScopeDirectory, type WorkspaceContext } from "./workspace-scope.ts";
import { hostedTenantContext } from "./hosted-tenant.ts";
import { createLocalAuthStrategy, isLocalSession } from "./local-session.ts";

const provider: ScopeProvider = {
  id: "local", provider_id: "local", label: "Local", display_name: "Local",
  description: null, levels: [], metadata: {},
};
export const localContext: WorkspaceContext = { provider, path: null, singleTenant: true, localDevelopment: true };

export const localDirectory: ScopeDirectory = {
  async providers(signal) { signal.throwIfAborted(); return [provider]; },
  async options() { return []; },
  async resolve(selected, target, signal) {
    signal.throwIfAborted();
    if (selected.provider_id !== provider.provider_id || target !== null) throw new Error("Local mode has no scope selection.");
    return localContext;
  },
};

export function createSessionScopeDirectory(session: WorkspaceSession, client: WorkspaceSession, fetcher?: typeof fetch): ScopeDirectory {
  if (isLocalSession(session)) return localDirectory;
  const directory = createSdkScopeDirectory(client, fetcher), flat = hostedTenantContext(session);
  if (!flat) return directory;
  return {
    async providers(signal) { await directory.providers(signal); return [flat.provider]; },
    async options(_provider, _index, _parents, signal) { signal.throwIfAborted(); return []; },
    async resolve(provider, target, signal) {
      if (provider.provider_id !== flat.provider.provider_id || target !== null) throw new Error("This site has no scope selection.");
      await directory.resolve(provider, null, signal);
      return flat;
    },
  };
}

export function createLocalWorkspace(config: RuntimeConfig, origin: string): AuthenticatedWorkspace {
  if (config.mode !== "local" || !["localhost", "127.0.0.1", "[::1]"].includes(new URL(origin).hostname)) {
    throw new Error("Local mode requires a loopback origin");
  }
  const agentflow = workspaceSession(`${origin}${config.agentflow.proxyPath}`, createLocalAuthStrategy());
  return { signInClient: null, agentflow, tenantMode: "single", displayName: "Local developer", email: null, scopes: null };
}
