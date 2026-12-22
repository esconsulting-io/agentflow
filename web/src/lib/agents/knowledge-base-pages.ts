import { listKnowledgeBasesApiV1KnowledgeBasesGet, type ListKnowledgeBasesApiV1KnowledgeBasesGetData } from "@es-agentflow/sdk";
import { parseKnowledgeBaseSummary } from "../responses/knowledge-bases.ts";
import type { KnowledgeBaseSummary } from "../responses/knowledge-bases.ts";
import type { SdkAgentsContext } from "./sdk-context.ts";

type Filter = Pick<NonNullable<ListKnowledgeBasesApiV1KnowledgeBasesGetData["query"]>, "include_unavailable">;

export async function everyKnowledgeBase(request: ReturnType<SdkAgentsContext["core"]>, filter: Filter): Promise<KnowledgeBaseSummary[]> {
  const all = new Map<string, KnowledgeBaseSummary>(), read = new Set<string>();
  let cursor: string | null = null;
  do {
    const { data, response }: Awaited<ReturnType<typeof page>> = await page(cursor);
    if (!Array.isArray(data)) throw new Error("Invalid knowledge base list.");
    for (const row of data) {
      const base = parseKnowledgeBaseSummary(row);
      if (!all.has(base.id)) all.set(base.id, base);
    }
    cursor = response.headers.get("X-Next-Cursor");
    if (cursor !== null && read.has(cursor)) throw new Error("The knowledge base list did not advance.");
    if (cursor !== null) read.add(cursor);
  } while (cursor !== null);
  return [...all.values()];

  function page(after: string | null) {
    return listKnowledgeBasesApiV1KnowledgeBasesGet({ ...request(), query: { ...filter, management_view: false, limit: 100, ...(after === null ? {} : { cursor: after }) } });
  }
}
