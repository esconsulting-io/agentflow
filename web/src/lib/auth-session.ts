import type { Auth0ClientOptions } from "@auth0/auth0-spa-js";
import type { OidcClientOptions } from "./oidc-client.ts";
import type { SignInClient } from "./sign-in-client.ts";
import { hasAuthSettings, type RuntimeConfig } from "./runtime-config.ts";
import { parseAgentsRoute } from "./agents.ts";
import { scopesPath } from "./standalone-access.ts";
import { modelAccessPath } from "./model-access.ts";
import { isAdminSurfacePath } from "./admin-surface-routes.ts";

const APP_PATHS = new Set(["/",scopesPath,modelAccessPath,"/configuration/cost","/configuration/usage","/configuration/tools","/configuration/artifacts","/configuration/skills","/configuration/guardrails","/configuration/mentions","/context/knowledge-bases","/context/files","/context/wiki","/context/about-you","/context/brand","/chat","/chat/conversations"]);

export function safeReturnTo(value: unknown, origin: string, hostPage?: (path: string) => boolean): string {
  if (typeof value !== "string" || !value.startsWith("/") ||
    value.startsWith("//") || /[\\\u0000-\u0020\u007f]/.test(value)) return "/";
  try {
    const url = new URL(value, origin);
    const route = parseAgentsRoute(url.pathname);
    if (url.origin !== new URL(origin).origin || !(hostPage?.(url.pathname) || APP_PATHS.has(url.pathname) || isAdminSurfacePath(url.pathname) || route.kind === "list" || route.kind === "detail")) return "/";
    return `${url.pathname}${url.search}${url.hash}`;
  } catch { return "/"; }
}

export function createAuthSession<Client extends Pick<SignInClient, "loginWithRedirect">>(
  createAuth0Client: (options: Auth0ClientOptions) => Client,
  createOidcClient: (options: OidcClientOptions) => Client,
) {
  let cached: { key: string; client: Client } | null = null;

  function clientFor<Options>(options: Options, create: (options: Options) => Client): Client {
    const key = JSON.stringify(options);
    if (!cached || cached.key !== key) cached = { key, client: create(options) };
    return cached.client;
  }

  function getClient(config: RuntimeConfig, origin: string): Client {
    if (!hasAuthSettings(config)) throw new Error("Sign-in is not configured for this app.");
    const redirectUri = new URL(config.auth.callbackPath, origin).toString();
    const scope = [...new Set(["openid", "profile", "email", ...config.agentflow.scopes])].join(" ");
    if (config.auth.provider === "oidc") {
      const { issuer, clientId, audience } = config.auth.oidc!;
      return clientFor<OidcClientOptions>({ issuer, clientId, audience, redirectUri, scope }, createOidcClient);
    }
    const auth0 = config.auth.auth0;
    return clientFor<Auth0ClientOptions>({
      clientId: auth0.clientId!,
      domain: auth0.domain!,
      cacheLocation: "localstorage",
      useRefreshTokens: true,
      useRefreshTokensFallback: true,
      authorizationParams: { audience: auth0.audience!, redirect_uri: redirectUri, scope },
    }, createAuth0Client);
  }

  async function signIn(config: RuntimeConfig, location: Pick<Location, "origin" | "pathname" | "search" | "hash">, hostPage?: (path: string) => boolean, supplied?: Client) {
    const client = supplied ?? getClient(config, location.origin);
    const hints = new URLSearchParams(location.search).getAll("organization");
    let organization: string | undefined;
    if ((config.agentflow.tenantMode === "standalone" || config.agentflow.tenantSwitching) && hints.length) {
      if (hints.length !== 1 || !/^org_[A-Za-z0-9]{6,128}$/.test(hints[0]!)) throw new Error("This organization sign-in link is invalid.");
      organization = hints[0];
    }
    await client.loginWithRedirect({
      ...(organization ? { authorizationParams: { organization } } : {}),
      appState: { returnTo: safeReturnTo(`${location.pathname}${location.search}${location.hash}`, location.origin, hostPage) },
    });
  }

  return { getClient, signIn };
}
