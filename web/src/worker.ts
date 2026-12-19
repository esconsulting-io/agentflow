import { isTenantKey, tenantHeader } from "./lib/standalone-access.ts";
import { hasAuthSettings, isAuth0Domain, isAuthPath, isClaimNamespace, isNotice, isOidcSettings, isProxyPath, type RuntimeConfig } from "./lib/runtime-config.ts";

export interface Env {
  APP_NAME?: string;
  APP_SLUG?: string;
  APP_PREVIEW_MODE?: string;
  APP_NOTICE?: string;
  AUTH_PROVIDER?: string;
  AUTH_REQUIRED?: string;
  AUTH_CALLBACK_PATH?: string;
  AUTH_LOGOUT_PATH?: string;
  AUTH_CLAIM_NAMESPACE?: string;
  AUTH0_AUDIENCE?: string;
  AUTH0_CLIENT_ID?: string;
  AUTH0_DOMAIN?: string;
  OIDC_ISSUER?: string;
  OIDC_CLIENT_ID?: string;
  OIDC_AUDIENCE?: string;
  OIDC_PROVIDER?: string;
  AGENTFLOW_API_URL?: string;
  AGENTFLOW_ALLOW_INSECURE_UPSTREAM?: string;
  AGENTFLOW_PROXY_PATH?: string;
  AGENTFLOW_SCOPES?: string;
  /** "false" turns the Knowledge Bases section of agents off (P16). Unset, or anything else, leaves it on. */
  AGENTFLOW_FEATURE_KNOWLEDGE_BASES?: string;
  AGENTFLOW_TENANT_SWITCHING?: string;
  AGENTFLOW_TENANT_MODE?: string;
  AGENTFLOW_TENANT?: string;
  AGENTFLOW_WORKSPACE?: string;
}

const PROXY_PREFIX = "/api/agentflow";

function json(value: unknown, status = 200) {
  return Response.json(value, {
    status,
    headers: {
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

function parseScopes(value: string | undefined) {
  return Array.from(new Set((value ?? "").split(/[\s,]+/).map((item) => item.trim()).filter(Boolean)));
}

function apiOrigin(env: Env): URL | null {
  try {
    const url = new URL(env.AGENTFLOW_API_URL ?? "");
    const insecureAllowed = env.AGENTFLOW_ALLOW_INSECURE_UPSTREAM === "true";
    return (url.protocol === "https:" || insecureAllowed && url.protocol === "http:") && !url.username && !url.password &&
      url.pathname === "/" && !url.search && !url.hash ? url : null;
  } catch { return null; }
}

const oidcSettings = ["OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_AUDIENCE", "OIDC_PROVIDER"] as const;

export function authConflict(env: Env): string | null {
  const auth0 = Object.entries(env).filter(([name, value]) => name.startsWith("AUTH0_") && value !== undefined).map(([name]) => name);
  const oidc = oidcSettings.filter(name => env[name] !== undefined);
  return auth0.length && oidc.length
    ? `${auth0.join(", ")} and ${oidc.join(", ")} are both set. Remove the deprecated AUTH0_* variables, or the OIDC_* variables.` : null;
}

function runtimeConfig(env: Env): RuntimeConfig {
  const fixed = env.AGENTFLOW_TENANT_MODE === "fixed";
  const chatOnly = env.AGENTFLOW_WORKSPACE === "chat" && env.AGENTFLOW_TENANT_SWITCHING !== "true" &&
    (env.AGENTFLOW_TENANT_MODE === undefined || env.AGENTFLOW_TENANT_MODE === "token");
  const notice = env.APP_NOTICE?.trim();
  const proxyPath = env.AGENTFLOW_PROXY_PATH?.trim() || PROXY_PREFIX;
  const callbackPath = env.AUTH_CALLBACK_PATH?.trim() || "/auth/callback";
  const logoutPath = env.AUTH_LOGOUT_PATH?.trim() || "/auth/logout";
  const domain = env.AUTH0_DOMAIN?.trim();
  const namespace = env.AUTH_CLAIM_NAMESPACE?.trim();
  const claimNamespace = namespace && !namespace.endsWith("/") ? `${namespace}/` : namespace;
  const auth0 = {
    audience: env.AUTH0_AUDIENCE?.trim() || null,
    clientId: env.AUTH0_CLIENT_ID?.trim() || null,
    domain: isAuth0Domain(domain) ? domain : null,
  };
  const oidc = {
    issuer: env.OIDC_ISSUER?.trim(),
    clientId: env.OIDC_CLIENT_ID?.trim(),
    audience: env.OIDC_AUDIENCE?.trim() || null,
    provider: env.OIDC_PROVIDER?.trim(),
  };
  const config: RuntimeConfig = {
    app: {
      name: env.APP_NAME?.trim() || "AgentFlow",
      slug: env.APP_SLUG?.trim() || "agentflow-standalone-app",
      ...(isNotice(notice) ? { notice } : {}),
    },
    mode: "setup_required",
    auth: {
      provider: env.AUTH_PROVIDER === "auth0" || env.AUTH_PROVIDER === "oidc" ? env.AUTH_PROVIDER : null,
      required: true,
      callbackPath: isAuthPath(callbackPath) ? callbackPath : "/auth/callback",
      logoutPath: isAuthPath(logoutPath) ? logoutPath : "/auth/logout",
      ...(isClaimNamespace(claimNamespace) ? { claimNamespace } : {}),
      auth0,
      ...(env.AUTH_PROVIDER === "oidc" && isOidcSettings(oidc) ? { oidc } : {}),
    },
    agentflow: {
      enabled: false,
      ...(env.AGENTFLOW_TENANT_MODE === "standalone" ? { tenantMode: "standalone" as const } : {}),
      ...(fixed ? { tenantMode: "fixed" as const, tenant: env.AGENTFLOW_TENANT, tenantSwitching: false } : {}),
      proxyPath: isProxyPath(proxyPath) ? proxyPath : PROXY_PREFIX,
      scopes: parseScopes(env.AGENTFLOW_SCOPES),
      ...(env.AGENTFLOW_FEATURE_KNOWLEDGE_BASES?.trim().toLowerCase() === "false" ? { features: { knowledgeBases: false } } : {}),
      ...(chatOnly ? { workspace: "chat" as const } : {}),
    },
  };
  const tenantModeValid = env.AGENTFLOW_TENANT_MODE === undefined || ["token", "standalone", "fixed"].includes(env.AGENTFLOW_TENANT_MODE);
  const liveConfigured = tenantModeValid && (env.AGENTFLOW_WORKSPACE === undefined || chatOnly) && (!notice || isNotice(notice)) && hasAuthSettings(config) && apiOrigin(env) &&
    isProxyPath(proxyPath) && isAuthPath(callbackPath) && isAuthPath(logoutPath) &&
    (!claimNamespace || isClaimNamespace(claimNamespace)) &&
    (!fixed || isTenantKey(env.AGENTFLOW_TENANT ?? "") && env.AGENTFLOW_TENANT_SWITCHING !== "true") &&
    (env.AUTH_REQUIRED === undefined || env.AUTH_REQUIRED.trim().toLowerCase() === "true");
  const requestedMode = env.APP_PREVIEW_MODE?.trim().toLowerCase();
  config.mode = requestedMode === "true" ? "preview" : requestedMode === "false" && liveConfigured ? "live" : "setup_required";
  config.agentflow.enabled = config.mode === "live";
  if (config.agentflow.enabled && env.AGENTFLOW_TENANT_SWITCHING === "true") config.agentflow.tenantSwitching = true;
  return config;
}

function bearerToken(request: Request) {
  const value = request.headers.get("Authorization");
  const match = value?.match(/^Bearer\s+([^\s]+)$/i);
  return match?.[1] ?? null;
}

function apiError(code: string, detail: string, status: number) {
  return json({ error: code, detail }, status);
}

async function proxyAgentFlow(request: Request, env: Env, config: RuntimeConfig) {
  const url = new URL(request.url);
  const suffix = url.pathname.slice(config.agentflow.proxyPath.length);
  let validPath = suffix.startsWith("/api/v1/");
  try {
    validPath = validPath && suffix.split("/").every((segment) => {
      const decoded = decodeURIComponent(segment);
      return decoded !== "." && decoded !== ".." && !/[\\/]/.test(decoded);
    });
  } catch { validPath = false; }
  if (!validPath) {
    return apiError("not_found", "Only AgentFlow tenant API routes are available.", 404);
  }

  const methods = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"];
  if (!methods.includes(request.method)) {
    return new Response(null, { status: 405, headers: { Allow: methods.join(", "), "Cache-Control": "no-store" } });
  }
  const upstream = apiOrigin(env);
  if (config.mode !== "live" || !upstream) {
    return apiError("agentflow_unavailable", "This app is not connected to an AgentFlow tenant.", 503);
  }
  const token = bearerToken(request);
  if (!token) return apiError("unauthorized", "Sign in to access AgentFlow.", 401);
  request.signal.throwIfAborted();

  upstream.pathname = suffix;
  upstream.search = url.search;

  const headers = new Headers();
  for (const name of [
    "accept", "content-type", "last-event-id", "if-match", "if-none-match", "if-modified-since", "idempotency-key",
    "x-agentflow-scope-provider", "x-agentflow-scope-type", "x-agentflow-scope-id", "x-agentflow-scope-path",
  ]) {
    if (config.agentflow.tenantMode === "fixed" && name.startsWith("x-agentflow-scope-")) continue;
    const value = request.headers.get(name);
    if (value !== null) headers.set(name, value);
  }
  const selectedTenant = request.headers.get(tenantHeader);
  if (config.agentflow.tenantMode === "fixed") headers.set(tenantHeader, config.agentflow.tenant!);
  else if ((config.agentflow.tenantSwitching || config.agentflow.tenantMode === "standalone") && selectedTenant !== null) {
    if (!isTenantKey(selectedTenant)) return apiError("invalid_tenant", "Select a valid AgentFlow tenant.", 400);
    headers.set(tenantHeader, selectedTenant);
  }
  headers.set("Authorization", `Bearer ${token}`);
  headers.set("Accept", request.headers.get("Accept") || "application/json");

  const init: RequestInit & { duplex: "half" } = {
    method: request.method,
    headers,
    body: request.method === "GET" || request.method === "HEAD" ? undefined : request.body,
    duplex: "half",
    redirect: "manual",
    signal: request.signal,
  };
  try {
    const response = await fetch(upstream, init);
    const responseHeaders = new Headers(response.headers);
    responseHeaders.set("Cache-Control", "no-store");
    responseHeaders.set("X-Content-Type-Options", "nosniff");
    responseHeaders.delete("set-cookie");
    return new Response(response.body, {
      status: response.status,
      statusText: response.statusText,
      headers: responseHeaders,
    });
  } catch {
    request.signal.throwIfAborted();
    return apiError("agentflow_proxy_failed", "AgentFlow could not be reached.", 502);
  }
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const conflict = authConflict(env);
    if (conflict) {
      console.error(conflict);
      return apiError("auth_settings_conflict", conflict, 500);
    }
    if (url.pathname === "/.well-known/agentflow-cli.json") {
      if (request.method !== "GET") return new Response(null, { status: 405, headers: { Allow: "GET" } });
      const config = runtimeConfig(env);
      if (config.mode !== "live") return apiError("login_unavailable", "This app is not configured for live login.", 503);
      return json({
        version: 1,
        endpoint: new URL(config.agentflow.proxyPath, url.origin).href,
        auth: config.auth.oidc ? {
          provider: config.auth.provider,
          issuer: config.auth.oidc.issuer,
          client_id: config.auth.oidc.clientId,
          audience: config.auth.oidc.audience,
          scopes: config.agentflow.scopes,
        } : {
          provider: config.auth.provider,
          domain: config.auth.auth0.domain,
          client_id: config.auth.auth0.clientId,
          audience: config.auth.auth0.audience,
          scopes: config.agentflow.scopes,
        },
        tenant_mode: config.agentflow.tenantMode === "standalone" || config.agentflow.tenantSwitching ? "standalone" : "token",
      });
    }
    if (url.pathname === "/api/runtime-config") {
      if (request.method !== "GET") {
        return new Response(null, { status: 405, headers: { Allow: "GET" } });
      }
      return json(runtimeConfig(env));
    }
    const config = runtimeConfig(env);
    const prefix = config.agentflow.proxyPath;
    if (url.pathname === prefix || url.pathname.startsWith(`${prefix}/`)) {
      return proxyAgentFlow(request, env, config);
    }
    if (url.pathname.startsWith("/api/")) {
      return apiError("not_found", "This API route does not exist.", 404);
    }
    return new Response("Not found", { status: 404 });
  },
};
