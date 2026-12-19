import { createClient, listAgentsApiV1AgentsGet } from "@es-agentflow/sdk";
import type { MemberAgent } from "./standalone-access.ts";

export async function listRuntimeAgents(
  endpoint: string,
  accessToken: string,
  signal: AbortSignal,
  fetcher: typeof fetch = fetch,
): Promise<MemberAgent[]> {
  signal.throwIfAborted();
  const client = createClient({ baseUrl: endpoint, fetch: fetcher });
  const { data } = await listAgentsApiV1AgentsGet({
    client,
    headers: { Authorization: `Bearer ${accessToken}` },
    signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
    throwOnError: true,
  });
  signal.throwIfAborted();
  if (!Array.isArray(data)) throw new Error("Invalid runtime agent list.");
  return data.map(agent => {
    if (typeof agent?.id !== "string" || !agent.id || typeof agent.name !== "string" || !agent.name) {
      throw new Error("Invalid runtime agent.");
    }
    return { id: agent.id, name: typeof agent.display_name === "string" && agent.display_name || agent.name };
  });
}
