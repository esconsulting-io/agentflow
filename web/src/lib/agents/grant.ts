import { isLoopbackHttp } from "../runtime-config.ts";

// P16 · What an access token grants, read the way Core reads it. Kept apart from ./access.ts so that
// the sign-in path (src/lib/auth.ts) does not load the SDK before it has to.
//
// Core authorizes from the verified access token's claims (app/middleware/auth0_middleware.py,
// `_extract_token_scopes`): the `scope` string, the `permissions` list, `<namespace>permissions` for
// each claim namespace it is configured with, and `permissions` inside its custom claim object.
// This app cannot know which namespace or claim key a Core deployment is configured with, so it
// reads every claim of those shapes. That can only find more grants than Core would, never fewer:
// the page then offers an action Core refuses (and says so), and never hides one Core allows.
//
// The token is the signed-in user's own and is only decoded here, never verified, logged or kept:
// what the page shows is a convenience, and Core decides every request.

/** Decode the payload of the signed-in user's bearer for UI checks. Core verifies the token. */
export function accessTokenClaims(accessToken: string | null | undefined): Record<string, unknown> | null {
  const parts = typeof accessToken === "string" ? accessToken.split(".") : [];
  if (parts.length !== 3 || !parts[1]) return null;
  let claims: unknown;
  try {
    const base64 = parts[1].replace(/-/g, "+").replace(/_/g, "/"), bytes = Uint8Array.from(atob(base64.padEnd(Math.ceil(base64.length / 4) * 4, "=")), char => char.charCodeAt(0));
    claims = JSON.parse(new TextDecoder().decode(bytes));
  } catch { return null; }
  if (typeof claims !== "object" || claims === null || Array.isArray(claims)) return null;
  return claims as Record<string, unknown>;
}

export function principalId(accessToken: string, provider: string | undefined): string | undefined {
  const claims = accessTokenClaims(accessToken);
  if (!claims || !provider) return undefined;
  const { iss, sub, gty } = claims;
  if (typeof iss !== "string" || !(iss.startsWith("https://") || isLoopbackHttp(iss)) ||
      typeof sub !== "string" || !sub || sub !== sub.trim() ||
      gty === "client-credentials" || sub.endsWith("@clients")) return undefined;
  const segment = (value: string) => {
    const binary = Array.from(new TextEncoder().encode(value), byte => String.fromCharCode(byte)).join("");
    return btoa(binary).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
  };
  return `afp:v1:human:${segment(provider)}:${segment(iss.replace(/\/+$/, ""))}:${segment(sub)}`;
}

/**
 * The grants an access token carries, or null when that cannot be told (the token is not a JWT, or
 * its payload cannot be read). Null is not "no grants": a caller must not treat it as a refusal.
 */
export function tokenGrants(accessToken: string | null | undefined): string[] | null {
  const claims = accessTokenClaims(accessToken);
  if (!claims) return null;
  const grants: string[] = [];
  const list = (value: unknown) => { if (Array.isArray(value)) for (const item of value) { const text = String(item).trim();if (text) grants.push(text); } };
  for (const [key, value] of Object.entries(claims)) {
    if (key === "scope") { if (typeof value === "string") grants.push(...value.split(/\s+/).filter(Boolean)); }
    // `permissions`, and the same list under any claim namespace ("https://example.com/permissions").
    else if (key.endsWith("permissions")) list(value);
    // A custom claim object ("agentflow": { permissions: [...] }), under whatever key Core is configured with.
    else if (typeof value === "object" && value !== null && !Array.isArray(value)) list((value as { permissions?: unknown }).permissions);
  }
  return [...new Set(grants)];
}

const tenantAdminGrants = new Set(['agentflow:admin', 'agentflow:admin:*', 'agentflow:*', '*']);
export function isTenantAdminScope(grants: readonly string[] | null) {
  return grants?.some(value => value.split(/\s+/).some(scope => tenantAdminGrants.has(scope))) ?? false;
}
