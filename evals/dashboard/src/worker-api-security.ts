export const ID_PATTERN = /^[a-zA-Z0-9_-]{1,64}$/;

export interface SecurityEnv {
  EVALS_API_TOKEN?: string;
  CF_ACCESS_CLIENT_ID?: string;
  CF_ACCESS_CLIENT_SECRET?: string;
  EVALS_CORS_ORIGIN?: string;
}

export function corsHeaders(_request: Request, env: SecurityEnv): Record<string, string> {
  // Same-origin SPA needs no CORS. Only emit Allow-Origin when explicitly configured
  // (e.g. local Vite at http://localhost:5173). Never default to "*" or reflect Origin.
  const allowOrigin = env.EVALS_CORS_ORIGIN?.trim();
  if (!allowOrigin) {
    return {};
  }

  return {
    "Access-Control-Allow-Origin": allowOrigin,
    "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
    "Access-Control-Allow-Headers":
      "Content-Type, Authorization, CF-Access-Client-Id, CF-Access-Client-Secret",
    Vary: "Origin",
  };
}

export function authConfigured(env: SecurityEnv): boolean {
  return Boolean(env.EVALS_API_TOKEN?.trim() || env.CF_ACCESS_CLIENT_ID?.trim());
}

export function isWriteAuthorized(request: Request, env: SecurityEnv): boolean {
  const bearer = request.headers.get("Authorization");
  if (bearer?.startsWith("Bearer ")) {
    const token = bearer.slice("Bearer ".length).trim();
    if (token && env.EVALS_API_TOKEN && token === env.EVALS_API_TOKEN) {
      return true;
    }
  }

  const cfClientId = request.headers.get("CF-Access-Client-Id");
  const cfClientSecret = request.headers.get("CF-Access-Client-Secret");
  if (
    cfClientId &&
    cfClientSecret &&
    env.CF_ACCESS_CLIENT_ID &&
    env.CF_ACCESS_CLIENT_SECRET &&
    cfClientId === env.CF_ACCESS_CLIENT_ID &&
    cfClientSecret === env.CF_ACCESS_CLIENT_SECRET
  ) {
    return true;
  }

  return false;
}

export function validateId(value: unknown, field = "id"): string | null {
  if (typeof value !== "string" || !value) {
    return `Invalid ${field}: must be a non-empty string matching ${ID_PATTERN}`;
  }
  if (!ID_PATTERN.test(value)) {
    return `Invalid ${field}: must match ${ID_PATTERN}`;
  }
  return null;
}

export function resolveEntityId(value: unknown): { id: string } | { error: string } {
  if (value == null || value === "") {
    return { id: crypto.randomUUID() };
  }
  if (typeof value !== "string") {
    return { error: "Invalid id" };
  }
  const idError = validateId(value);
  if (idError) {
    return { error: idError };
  }
  return { id: value };
}

export function requireValidatedId(value: unknown, field = "id"): { id: string } | { error: string } {
  const idError = validateId(value, field);
  if (idError) {
    return { error: idError };
  }
  return { id: value as string };
}
