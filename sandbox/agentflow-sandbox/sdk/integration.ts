import { callHost } from "./host_rpc.ts";

export type IntegrationRequestOptions = {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  headers?: Record<string, string>;
  body?: unknown;
};

async function credential(
  integrationId: string,
): Promise<Record<string, string>> {
  const result = await callHost("integration.credential", {
    integration_id: integrationId,
  });
  if (!result || typeof result !== "object" || Array.isArray(result)) {
    throw new Error("integration.credential returned an invalid payload");
  }
  const credentials: Record<string, string> = {};
  for (
    const [key, value] of Object.entries(result as Record<string, unknown>)
  ) {
    if (typeof value !== "string") {
      throw new Error(
        `integration.credential field ${key} must be a string`,
      );
    }
    credentials[key] = value;
  }
  return credentials;
}

/** An HTTP client for a saved custom API integration. Authentication stays authoritative. */
function client(integrationId: string) {
  async function request<T = unknown>(
    path: string,
    options: IntegrationRequestOptions = {},
  ): Promise<T> {
    // Reject absolute URLs before resolving credentials, including backslash and protocol-relative forms.
    if (
      typeof path !== "string" || path !== path.trim() ||
      /^[a-z][a-z0-9+.-]*:/i.test(path) || path.startsWith("//") ||
      path.includes("\\")
    ) {
      throw new Error("Integration requests require a relative API path");
    }
    const connection = await credential(integrationId);
    if (!connection.base_url) {
      throw new Error("integration.client requires a custom API integration");
    }
    const base = new URL(connection.base_url);
    // An empty path calls the saved endpoint exactly; child paths join below it.
    const url = path === "" ? new URL(base.href) : new URL(
      path.replace(/^\//, ""),
      base.href.replace(/\/$/, "") + "/",
    );
    if (
      url.origin !== base.origin || url.protocol !== "https:" || url.username ||
      url.password
    ) {
      throw new Error(
        "Integration requests must use the saved HTTPS API origin",
      );
    }
    const headers = new Headers(options.headers);
    if (connection.auth_type !== "none" && !connection.api_key) {
      throw new Error("Integration credentials are not configured");
    }
    switch (connection.auth_type) {
      case "api_key":
        if (!connection.auth_header_name) {
          throw new Error("Integration authentication is not configured");
        }
        headers.set(connection.auth_header_name, connection.api_key);
        break;
      case "bearer":
        headers.set("Authorization", `Bearer ${connection.api_key}`);
        break;
      case "api_key_query":
        if (!connection.auth_query_param) {
          throw new Error("Integration authentication is not configured");
        }
        url.searchParams.set(connection.auth_query_param, connection.api_key);
        break;
      case "none":
        break;
      default:
        throw new Error("Unsupported integration authentication method");
    }
    const body = options.body === undefined ? undefined : JSON.stringify(options.body);
    if (body !== undefined) headers.set("Content-Type", "application/json");
    let response: Response;
    try {
      response = await fetch(url, {
        method: options.method ?? "GET",
        headers,
        body,
        redirect: "error",
      });
    } catch {
      // Query credentials and URLs must never leak through transport errors.
      throw new Error("Integration request failed");
    }
    if (!response.ok) {
      throw new Error(`Integration API returned HTTP ${response.status}`);
    }
    if (response.status === 204) return undefined as T;
    try {
      return await response.json() as T;
    } catch {
      throw new Error("Integration API returned invalid JSON");
    }
  }
  return {
    request,
    get: <T = unknown>(path: string) => request<T>(path),
    post: <T = unknown>(path: string, body?: unknown) => request<T>(path, { method: "POST", body }),
    put: <T = unknown>(path: string, body?: unknown) => request<T>(path, { method: "PUT", body }),
    patch: <T = unknown>(path: string, body?: unknown) =>
      request<T>(path, { method: "PATCH", body }),
    delete: <T = unknown>(path: string) => request<T>(path, { method: "DELETE" }),
  };
}

export const integration = { credential, client };
