import { callHost } from "./host_rpc.ts";

export type IntegrationRequestOptions = {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  headers?: Record<string, string>;
  body?: unknown;
};

/** @deprecated Migrate saved tools to integration.client before disabling raw credentials. */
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
    const response = await callHost("integration.request", {
      integration_id: integrationId,
      path,
      options,
    }) as { status: number; data: T };
    return response.status === 204 ? undefined as T : response.data;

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
