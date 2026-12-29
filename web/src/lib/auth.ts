import { listRuntimeAgents } from "./runtime-agents.ts";
import { authorizeHostedTenant } from "./hosted-tenant.ts";
import type { InjectionKey, Ref } from "vue";
import { Auth0Client } from "@auth0/auth0-spa-js";
import { workspaceSession, type WorkspaceAuth } from "./core-session.ts";
import type { AuthenticatedWorkspace, RuntimeConfig } from "./types";
import { createAuthSession } from "./auth-session.ts";
import { createOidcClient } from "./oidc-client.ts";
import type { SignInClient } from "./sign-in-client.ts";
import { createCallbackHandler } from "./auth-callback.ts";
import { createScopeAdmin, createStandaloneAccess, tenantHeader } from "./standalone-access.ts";
import { hasAuthSettings } from "./runtime-config.ts";
import { principalId, tokenGrants } from "./agents/grant.ts";

const session = createAuthSession<SignInClient>((options) => new Auth0Client(options) as SignInClient, createOidcClient);
const callback = createCallbackHandler(session.getClient);

export function completeCallback(config: RuntimeConfig, url: string, hostPage?: (path: string) => boolean, client?: SignInClient) {
  return callback(config, url, window.location.origin, hostPage, client);
}

export interface AuthStatus {
  workspace: AuthenticatedWorkspace | null;
  error: string | null;
}

function tenantLabelFromAccessToken(token: string | undefined, claimNamespace: string | undefined): string | undefined {
  const segments = token?.split(".");
  if (!claimNamespace || segments?.length !== 3) return undefined;
  try {
    // Display only. AgentFlow verifies the token and authorizes workspace requests.
    const payload = atob(segments[1].replace(/-/g, "+").replace(/_/g, "/"));
    const tenant: unknown = JSON.parse(payload)?.[`${claimNamespace}tenant`];
    return typeof tenant === "string" ? tenant.trim() || undefined : undefined;
  } catch {
    return undefined;
  }
}

export async function restoreWorkspace(
  config: RuntimeConfig,
  supplied?: SignInClient,
): Promise<AuthStatus> {
  if (config.mode !== "live" || !config.agentflow.enabled || !hasAuthSettings(config)) {
    return { workspace: null, error: "The live workspace is not configured yet." };
  }

  try {
    const client = supplied ?? session.getClient(config, window.location.origin);

    if (!await client.isAuthenticated()) await client.checkSession();
    const isAuthenticated = await client.isAuthenticated();
    if (!isAuthenticated) return { workspace: null, error: null };
    const accessToken = await client.getTokenSilently();
    // What the token grants, read as Core reads it; null when that cannot be told (P16). The token itself is not kept.
    const scopes = tokenGrants(accessToken);

    const profile = await client.getUser();
    if (!profile) return { workspace: null, error: "Your identity provider did not return a user profile." };

    const principalProvider = config.auth.provider === "oidc" ? config.auth.oidc!.provider : "auth0";
    const owner = accessToken && principalId(accessToken, principalProvider);
    const memberFetch: typeof fetch = async (input, init) => {
      const response = await fetch(input, init);
      if (profile.sub && (await client.getUser())?.sub !== profile.sub) throw new Error("Sign-in changed.");
      return response;
    };
    const token = async (forceRefresh = false) => {
      const result = await client.getTokenSilently({ cacheMode: forceRefresh ? "off" : "on" });
      if (!result) throw new Error("Your identity provider did not return an access token.");
      if (config.agentflow.tenantSwitching && owner && principalId(result, principalProvider) !== owner) {
        throw new Error("Sign-in changed.");
      }
      return result;
    };

    const strategy: WorkspaceAuth = {
      principalProvider,
      async headers() {
        return {
          Authorization: `Bearer ${await token()}`,
        };
      },
      async refresh() {
        await token(true);
      },
    };

    const endpoint = `${window.location.origin}${config.agentflow.proxyPath}`;
    const fixedTenant = config.agentflow.tenantMode === "fixed" ? config.agentflow.tenant : undefined;
    const agentflow = workspaceSession(endpoint, strategy, fixedTenant ? { [tenantHeader]: fixedTenant } : {});
    let fixedRole: "admin" | "member" | undefined;
    if (fixedTenant) {
      try { fixedRole = await authorizeHostedTenant(agentflow, fixedTenant); }
      catch { return { workspace: null, error: "Your account does not have the tenant-wide access this site requires." }; }
    }
    const tenantAccess = config.agentflow.tenantSwitching ? {
      ...createStandaloneAccess(endpoint, token, (runtimeToken, signal) =>
        listRuntimeAgents(endpoint, runtimeToken, signal, memberFetch), memberFetch),
      adminClient: (tenant: string) => workspaceSession(endpoint, strategy, { [tenantHeader]: tenant }),
      scopeAdmin: (tenant: string) => createScopeAdmin(endpoint, token, tenant),
    } : undefined;

    const displayName =
      profile.name?.trim() || profile.nickname?.trim() || profile.email?.trim() || "AgentFlow user";
    return {
      workspace: {
        signInClient: client,
        agentflow,
        tenantAccess,
        scopeAdmin: tenantAccess || fixedTenant ? undefined : createScopeAdmin(endpoint, token),
        tenantLabel: fixedTenant ?? (tenantAccess ? undefined : tenantLabelFromAccessToken(accessToken, config.auth.claimNamespace)),
        claimNamespace: config.auth.claimNamespace,
        tenantRole: fixedRole,
        tenantMode: config.agentflow.tenantMode ?? "token",
        displayName,
        scopes,
        email: profile.email ?? null,
      },
      error: null,
    };
  } catch (error) {
    return { workspace: null, error: "Your session could not be restored. Please sign in again." };
  }
}

export async function signIn(config: RuntimeConfig, hostPage?: (path: string) => boolean, client?: SignInClient) {
  await session.signIn(config, window.location, hostPage, client);
}

export async function signOut(workspace: AuthenticatedWorkspace) {
  if (!workspace.signInClient) return;
  await workspace.signInClient.logout({
    logoutParams: { returnTo: window.location.origin },
  });
}

export const sessionSignInKey: InjectionKey<{ start: () => Promise<void>; pending: Readonly<Ref<boolean>> }> = Symbol("session sign-in");
