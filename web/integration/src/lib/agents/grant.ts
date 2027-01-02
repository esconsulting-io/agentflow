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

export function auth0PrincipalId(accessToken: string): string | undefined {
  const claims = accessTokenClaims(accessToken);
  if (!claims) return undefined;
  const { iss, sub, gty } = claims;
  if (typeof iss !== "string" || !iss.startsWith("https://") ||
      typeof sub !== "string" || !sub || sub !== sub.trim() ||
      gty === "client-credentials" || sub.endsWith("@clients")) return undefined;
  const segment = (value: string) => {
    const binary = Array.from(new TextEncoder().encode(value), byte => String.fromCharCode(byte)).join("");
    return btoa(binary).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
  };
  return `afp:v1:human:${segment("auth0")}:${segment(iss.replace(/\/+$/, ""))}:${segment(sub)}`;
}

export function tokenGrants(accessToken: string | null | undefined): string[] | null {
  const claims = accessTokenClaims(accessToken);
  if (!claims) return null;
  const grants: string[] = [];
  const list = (value: unknown) => { if (Array.isArray(value)) for (const item of value) { const text = String(item).trim();if (text) grants.push(text); } };
  for (const [key, value] of Object.entries(claims)) {
    if (key === "scope") { if (typeof value === "string") grants.push(...value.split(/\s+/).filter(Boolean)); }

    else if (key.endsWith("permissions")) list(value);

    else if (typeof value === "object" && value !== null && !Array.isArray(value)) list((value as { permissions?: unknown }).permissions);
  }
  return [...new Set(grants)];
}

const tenantAdminGrants = new Set(['agentflow:admin', 'agentflow:admin:*', 'agentflow:*', '*']);
export function isTenantAdminScope(grants: readonly string[] | null) {
  return grants?.some(value => value.split(/\s+/).some(scope => tenantAdminGrants.has(scope))) ?? false;
}
