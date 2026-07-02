import { callHost } from "./host_rpc.ts";

export const integration = {
  /** Resolve tenant/platform credential fields for a declared integration id. */
  async credential(integrationId: string): Promise<Record<string, string>> {
    const result = await callHost("integration.credential", { integration_id: integrationId });
    if (!result || typeof result !== "object" || Array.isArray(result)) {
      throw new Error("integration.credential returned an invalid payload");
    }
    const credentials: Record<string, string> = {};
    for (const [key, value] of Object.entries(result as Record<string, unknown>)) {
      if (typeof value !== "string") {
        throw new Error(`integration.credential field ${key} must be a string`);
      }
      credentials[key] = value;
    }
    return credentials;
  },
};
