export interface OidcSettings {
  issuer: string;
  clientId: string;
  audience: string | null;
  provider: string;
}

export interface RuntimeConfig {
  app: {
    name: string; slug: string;
    notice?: string;
  };
  mode: "preview" | "live" | "local" | "setup_required";
  auth: {
    provider: "auth0" | "oidc" | null;
    required: boolean;
    callbackPath: string;
    logoutPath: string;
    claimNamespace?: string;
    auth0: {
      audience: string | null;
      clientId: string | null;
      domain: string | null;
    };
    oidc?: OidcSettings;
  };
  agentflow: {
    enabled: boolean; proxyPath: string; scopes: string[]; tenantSwitching?:boolean; tenantMode?:"token"|"standalone"|"single"|"fixed"; tenant?: string;
    /** Sections of this app that can be turned off for a deployment (P16). A feature that is not named is on. It hides UI only. */
    features?: { knowledgeBases?: boolean };
    workspace?: "chat";
  };
}

export const maxNoticeLength = 300;

export function isNotice(value: unknown): value is string {
  return typeof value === "string" && value.trim() === value && value.length > 0 && value.length <= maxNoticeLength && !/\p{Cc}/u.test(value);
}

function isLocalPath(value: unknown): value is string {
  return typeof value === "string" && /^\/[A-Za-z0-9._~/-]*$/.test(value) &&
    !value.includes("//") && !value.split("/").some((part) => part === "." || part === "..");
}

export function isAuthPath(value: unknown): value is string {
  return isLocalPath(value) && value !== "/" && value !== "/api" && !value.startsWith("/api/");
}

export function isProxyPath(value: unknown): value is string {
  return isLocalPath(value) && value.startsWith("/api/") && !value.endsWith("/") &&
    value !== "/api/runtime-config" && !value.startsWith("/api/runtime-config/");
}

export function isClaimNamespace(value: unknown): value is string {
  return typeof value === "string" && value.endsWith("/") && /^https?:\/\/\S+$/.test(value) && URL.canParse(value);
}

export function isAuth0Domain(value: unknown): value is string {
  return typeof value === "string" && value.length <= 253 && value.split(".").length > 1 &&
    value.split(".").every((label) => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(label));
}

export function isLoopbackHttp(value: string): boolean {
  if (!URL.canParse(value)) return false;
  const { protocol, hostname } = new URL(value);
  return protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(hostname);
}

function isIssuer(value: unknown): value is string {
  if (typeof value !== "string" || /[\s?#]/.test(value) || !URL.canParse(value)) return false;
  const url = new URL(value);
  return (url.protocol === "https:" || isLoopbackHttp(value)) && !url.username && !url.password;
}

export function isOidcSettings(value: unknown): value is OidcSettings {
  return record(value) && isIssuer(value.issuer) && text(value.clientId) && nullableText(value.audience) &&
    typeof value.provider === "string" && /^[a-z0-9][a-z0-9._-]{0,62}$/.test(value.provider);
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
function text(value: unknown): value is string {
  return typeof value === "string" && value.trim().length > 0;
}
function nullableText(value: unknown) { return value === null || text(value); }

export function hasAuthSettings(config: RuntimeConfig): boolean {
  const auth0 = config.auth.auth0;
  if (!config.auth.required) return false;
  return config.auth.provider === "oidc" ? isOidcSettings(config.auth.oidc)
    : config.auth.provider === "auth0" && Boolean(auth0.audience && auth0.clientId && auth0.domain);
}

export function isRuntimeConfig(value: unknown): value is RuntimeConfig {
  if (!record(value) || !record(value.app) || !record(value.auth) || !record(value.agentflow)) return false;
  const { app, auth, agentflow } = value;
  if (!record(auth.auth0)) return false;
  const auth0 = auth.auth0;
  if (!text(app.name) || !text(app.slug) || (app.notice !== undefined && !isNotice(app.notice)) ||
    (value.mode !== "preview" && value.mode !== "live" && value.mode !== "local" && value.mode !== "setup_required") ||
    typeof auth.required !== "boolean" || (auth.provider !== null && auth.provider !== "auth0" && auth.provider !== "oidc") ||
    (auth.oidc !== undefined && (auth.provider !== "oidc" || !isOidcSettings(auth.oidc))) ||
    !isAuthPath(auth.callbackPath) || !isAuthPath(auth.logoutPath) ||
    (auth.claimNamespace !== undefined && !isClaimNamespace(auth.claimNamespace)) ||
    !nullableText(auth0.audience) || !nullableText(auth0.clientId) ||
    !(auth0.domain === null || isAuth0Domain(auth0.domain)) ||
    typeof agentflow.enabled !== "boolean" || !isProxyPath(agentflow.proxyPath) ||
    (agentflow.tenantSwitching !== undefined && typeof agentflow.tenantSwitching !== "boolean") ||
    (agentflow.tenantMode !== undefined && agentflow.tenantMode !== "token" && agentflow.tenantMode !== "standalone" && agentflow.tenantMode !== "single" && agentflow.tenantMode !== "fixed") ||
    !Array.isArray(agentflow.scopes) || !agentflow.scopes.every((scope) => text(scope) && !/\s/.test(scope)) ||
    !(agentflow.features === undefined || record(agentflow.features) &&
      (agentflow.features.knowledgeBases === undefined || typeof agentflow.features.knowledgeBases === "boolean"))) return false;
  if (agentflow.workspace !== undefined && (agentflow.workspace !== "chat" || agentflow.tenantSwitching === true ||
    (agentflow.tenantMode !== undefined && agentflow.tenantMode !== "token"))) return false;
  if (agentflow.tenantMode === "fixed") return value.mode === "live" && agentflow.enabled && hasAuthSettings(value as unknown as RuntimeConfig) &&
    agentflow.tenantSwitching === false && typeof agentflow.tenant === "string" && /^[a-z0-9][a-z0-9_-]{0,62}$/.test(agentflow.tenant);
  if (agentflow.tenant !== undefined) return false;
  if (value.mode === "local") return agentflow.enabled && auth.required === false && auth.provider === null &&
    auth0.audience === null && auth0.clientId === null && auth0.domain === null &&
    agentflow.tenantMode === "single" && agentflow.tenantSwitching === false && agentflow.scopes.length === 0;
  if (auth.required !== true || agentflow.tenantMode === "single") return false;
  return value.mode === "live"
    ? agentflow.enabled && hasAuthSettings(value as unknown as RuntimeConfig)
    : !agentflow.enabled;
}
