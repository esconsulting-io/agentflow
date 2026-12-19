import { routedViews } from "./routed-views.ts";
import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import type { ChatEntry } from "./live-chat.ts";

const labRoots = { experiments: routedViews.experiments.path, explorer: routedViews.explorer.path };
const labRootPattern = new RegExp(`^(${Object.values(labRoots).map(path => path.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})(?:/([^/]+))?/?$`);

export interface Lane {
  name: string; content: string; feedback: "Positive" | "Negative" | "None"; error?: string;
  slotId?: string; conversationId?: string; messageId?: string; scope?: string; status?: string; recommendation?: string; observed?: boolean;
  feedbackAvailable?: boolean; feedbackPartId?: string; traceAvailable?: boolean; promotionAvailable?: boolean;
  experimentSeed?: AgentLabSeedRequest;
  chat?: ChatEntry[];
  reasoning?: string;
}
export interface Turn { id?: string; prompt: string; lanes: Lane[] }
export interface Experiment { id: string; title: string; type: string; candidates: string[]; updated: string; turns: Turn[] }
export interface LabConversation { id: string; title: string; owner: string; agent: string; feedback: Lane["feedback"]; updated: string; turns: Turn[] }
export type LabPage = "experiments" | "explorer";
export interface LabRoute {
  page: LabPage; recordId: string | null; pathname: string; search: string;
  query: string; sort: "title" | "updated"; ascending: boolean;
  owner: string; feedback: "all" | "positive" | "negative" | "none"; limit: number;
}
export interface LabRepository {
  readonly mode: "demo";
  listExperiments(signal: AbortSignal): Promise<Experiment[]>;
  listConversations(signal: AbortSignal): Promise<LabConversation[]>;
}

export const labConversationPageSize = 3;

export function parseLabRoute(pathname: string, search = ""): LabRoute | null {
  const match = labRootPattern.exec(pathname);
  if (!match) return null;
  let recordId: string | null = null;
  try { recordId = match[2] ? decodeURIComponent(match[2]) : null; } catch { return null; }
  if (recordId?.includes("/")) return null;
  const params = new URLSearchParams(search), feedback = params.get("feedback");
  const limit = Number(params.get("limit"));
  return {
    page: match[1] === labRoots.experiments ? "experiments" : "explorer", recordId, pathname, search,
    query: params.get("q") ?? "", sort: params.get("sort") === "title" ? "title" : "updated",
    ascending: params.get("direction") === "asc", owner: params.get("owner") ?? "all",
    feedback: feedback === "positive" || feedback === "negative" || feedback === "none" ? feedback : "all",
    limit: Number.isSafeInteger(limit) && limit >= labConversationPageSize ? limit : labConversationPageSize,
  };
}

export function labPath(route: LabRoute, recordId: string | null = route.recordId, updates: Record<string, string | null> = {}) {
  const params = new URLSearchParams(route.search);
  for (const [key, value] of Object.entries(updates)) {
    if (value === null || value === "") params.delete(key); else params.set(key, value);
  }
  const path = recordId === null ? labRoots[route.page]
    : route.page === "experiments" ? routedViews.experiment.path.replace(":recordId", encodeURIComponent(recordId))
      : `${labRoots.explorer}/${encodeURIComponent(recordId)}`;
  return path + (params.size ? `?${params}` : "");
}

export function visibleExperiments(records: readonly Experiment[], route: Pick<LabRoute, "query" | "sort" | "ascending">) {
  const query = route.query.trim().toLocaleLowerCase(), sign = route.ascending ? 1 : -1;
  return records.filter(item => `${item.title} ${item.candidates.join(" ")}`.toLocaleLowerCase().includes(query))
    .sort((a, b) => {
      const order = route.sort === "updated"
        ? Date.parse(a.updated) - Date.parse(b.updated)
        : a.title.localeCompare(b.title);
      return sign * (order || a.id.localeCompare(b.id));
    });
}

export function filteredConversations(records: readonly LabConversation[], route: Pick<LabRoute, "owner" | "feedback">) {
  return records.filter(item => (route.owner === "all" || item.owner === route.owner) &&
    (route.feedback === "all" || item.feedback.toLowerCase() === route.feedback));
}

export const labDateLabel = (value: string) => new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
}).format(new Date(value));
