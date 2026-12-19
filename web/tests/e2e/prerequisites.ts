import { isAuth0Domain, isAuthPath, isRuntimeConfig, type RuntimeConfig } from "../../src/lib/runtime-config.ts";

export const publicSettingNames = [
  "AGENTFLOW_E2E_BASE_URL", "AGENTFLOW_E2E_AUTH0_DOMAIN", "AGENTFLOW_E2E_AUTH0_CLIENT_ID",
  "AGENTFLOW_E2E_AUTH0_AUDIENCE", "AGENTFLOW_E2E_CALLBACK_URL", "AGENTFLOW_E2E_SCOPES",
  "AGENTFLOW_E2E_LOGIN_PATH", "AGENTFLOW_E2E_LOGIN_SELECTOR",
] as const;

export interface ApprovedSignIn {
  baseURL: string;
  domain: string;
  clientId: string;
  audience: string;
  callbackURL: string;
  scopes: string[];
  loginPath: string;
  loginSelector: string;
}

function requireSetting(condition: unknown, name: string): asserts condition {
  if (!condition) throw new Error(`Connected sign-in prerequisite missing or invalid: ${name}.`);
}

export function approvedSignIn(env: Record<string, string | undefined>): ApprovedSignIn {
  requireSetting(env.AGENTFLOW_E2E_ALLOW_AUTH0 === "true", "explicit Auth0 authorization");
  requireSetting(env.AGENTFLOW_E2E_ENVIRONMENT === "non-production", "non-production environment confirmation");
  const values = Object.fromEntries(publicSettingNames.map((name) => [name, env[name]]));
  for (const name of publicSettingNames) {
    requireSetting(typeof values[name] === "string" && !/[\u0000-\u001f\u007f]/.test(values[name]!), name);
    if (name !== "AGENTFLOW_E2E_SCOPES") requireSetting(values[name]!.trim().length > 0, name);
  }
  let base: URL;
  try { base = new URL(values.AGENTFLOW_E2E_BASE_URL!); }
  catch { throw new Error("Connected sign-in prerequisite missing or invalid: AGENTFLOW_E2E_BASE_URL."); }
  requireSetting(base.protocol === "https:" && !base.username && !base.password && base.pathname === "/" &&
    !base.search && !base.hash, "AGENTFLOW_E2E_BASE_URL (HTTPS app origin only)");
  const domain = values.AGENTFLOW_E2E_AUTH0_DOMAIN!;
  requireSetting(isAuth0Domain(domain), "AGENTFLOW_E2E_AUTH0_DOMAIN (hostname only)");
  requireSetting(/^[A-Za-z0-9_-]+$/.test(values.AGENTFLOW_E2E_AUTH0_CLIENT_ID!), "AGENTFLOW_E2E_AUTH0_CLIENT_ID");
  requireSetting(!/\s/.test(values.AGENTFLOW_E2E_AUTH0_AUDIENCE!), "AGENTFLOW_E2E_AUTH0_AUDIENCE");
  let callback: URL;
  try { callback = new URL(values.AGENTFLOW_E2E_CALLBACK_URL!); }
  catch { throw new Error("Connected sign-in prerequisite missing or invalid: AGENTFLOW_E2E_CALLBACK_URL."); }
  requireSetting(callback.origin === base.origin && isAuthPath(callback.pathname) && !callback.search &&
    !callback.hash && callback.href === values.AGENTFLOW_E2E_CALLBACK_URL, "AGENTFLOW_E2E_CALLBACK_URL (exact same-origin auth URL)");
  const loginPath = values.AGENTFLOW_E2E_LOGIN_PATH!;
  requireSetting(isAuthPath(loginPath) && loginPath !== "/authorize" && !loginPath.endsWith("/"), "AGENTFLOW_E2E_LOGIN_PATH");
  return {
    baseURL: base.origin, domain, clientId: values.AGENTFLOW_E2E_AUTH0_CLIENT_ID!,
    audience: values.AGENTFLOW_E2E_AUTH0_AUDIENCE!, callbackURL: callback.href,
    scopes: [...new Set(values.AGENTFLOW_E2E_SCOPES!.split(/[ ,]+/).filter(Boolean))],
    loginPath, loginSelector: values.AGENTFLOW_E2E_LOGIN_SELECTOR!,
  };
}

export function approvedCallback(env: Record<string, string | undefined>): ApprovedSignIn {
  requireSetting(env.AGENTFLOW_E2E_ALLOW_CALLBACK === "true", "explicit callback/code-exchange authorization");
  return approvedSignIn(env);
}

export function matchesApprovedRuntime(value: unknown, approved: ApprovedSignIn): value is RuntimeConfig {
  return isRuntimeConfig(value) && value.mode === "live" &&
    value.auth.auth0.domain === approved.domain && value.auth.auth0.clientId === approved.clientId &&
    value.auth.auth0.audience === approved.audience &&
    new URL(value.auth.callbackPath, approved.baseURL).href === approved.callbackURL &&
    value.agentflow.scopes.length === approved.scopes.length &&
    value.agentflow.scopes.every((scope) => approved.scopes.includes(scope));
}
