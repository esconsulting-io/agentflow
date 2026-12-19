import { labConversationPageSize } from "./agent-lab.ts";
import { routedViews } from "./routed-views.ts";

export const explorerRoot = routedViews.explorer.path;
const explorerPathPattern = new RegExp(`^${explorerRoot.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(?:/(?:c/)?([^/]+))?/?$`);
export const explorerFilterKeys = ["feedback", "userId", "owner", "topicId", "createdFrom", "createdBefore", "limit"] as const;
export type ExplorerFeedback = "positive" | "negative" | "none";
export type ExplorerSort = "title" | "updated";

export interface ExplorerFilters {
  topicId: string | null;
  ownerIds: string[];
  legacyOwner: string | null;
  feedback: ExplorerFeedback | null;
  createdFrom: string | null;
  createdBefore: string | null;
}

export interface ExplorerRoute {
  recordId: string | null;
  search: string;
  filters: ExplorerFilters;
  filterError: string | null;
  sort: ExplorerSort | null;
  direction: "asc" | "desc";
  query: string;
  demoPage: number;
}

export function explorerIdentifier(value: unknown, max = 255): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= max &&
    value !== "." && value !== ".." && !/[\s\u0000-\u001f\u007f/\\%?#]/u.test(value);
}

export function explorerOwnerId(value: unknown): value is string {
  return typeof value === "string" && value.length <= 1024 && /^afp:v1:(human|service|system):[A-Za-z0-9_-]+:[A-Za-z0-9_-]+:[A-Za-z0-9_-]+$/.test(value);
}

function validDate(value: string) {
  if (!/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(value) || value.startsWith("0000-")) return false;
  const timestamp = new Date(value);
  return Number.isFinite(timestamp.valueOf()) && timestamp.toISOString().slice(0, 10) === value;
}

export function parseExplorerRoute(pathname: string, search = ""): ExplorerRoute | null {
  const match = explorerPathPattern.exec(pathname);
  if (!match) return null;
  let recordId: string | null = null;
  if (match[1] && pathname !== `${explorerRoot}/c` && pathname !== `${explorerRoot}/c/`) {
    try { recordId = decodeURIComponent(match[1]); } catch { return null; }
    if (!explorerIdentifier(recordId)) return null;
  }

  const query = new URLSearchParams(search);
  const get = (key: string) => query.get(key) || null;
  const feedback = get("feedback"), topicId = get("topicId");
  const createdFrom = get("createdFrom"), createdBefore = get("createdBefore");
  const owners = (get("userId") ?? "").split(",").map(item => item.trim()).filter(Boolean);
  const validFeedback = feedback === "positive" || feedback === "negative" || feedback === "none" ? feedback : null;
  const invalidFilter = explorerFilterKeys.some(key => key !== "limit" && query.getAll(key).length > 1) ||
    feedback !== null && validFeedback === null ||
    topicId !== null && !explorerIdentifier(topicId, 100) ||
    createdFrom !== null && !validDate(createdFrom) ||
    createdBefore !== null && !validDate(createdBefore) ||
    createdFrom !== null && createdBefore !== null && createdBefore <= createdFrom ||
    owners.some(id => !explorerOwnerId(id));
  const sort = get("sort"), limit = Number(get("limit")), page = Number(get("page"));
  const legacyPage = Number.isSafeInteger(limit) && limit >= labConversationPageSize ? Math.ceil(limit / labConversationPageSize) : 1;

  return {
    recordId, search,
    filters: {
      topicId, feedback: validFeedback, createdFrom, createdBefore,
      ownerIds: [...new Set(owners)], legacyOwner: get("owner"),
    },
    sort: sort === "title" || sort === "updated" ? sort : null,
    direction: get("direction") === "desc" ? "desc" : "asc",
    filterError: invalidFilter ? "This Explorer link has invalid filters. Clear filters to continue." : null,
    query: get("q") ?? "",
    demoPage: Number.isSafeInteger(page) && page > 0 ? page : legacyPage,
  };
}

export function explorerPath(route: ExplorerRoute, recordId = route.recordId, changes: Record<string, string | null> = {}, demo = false) {
  const query = new URLSearchParams(route.search);
  for (const [key, value] of Object.entries(changes)) {
    if (value) query.set(key, value);
    else query.delete(key);
  }
  const suffix = recordId ? (demo ? "/" : "/c/") + encodeURIComponent(recordId) : "";
  return explorerRoot + suffix + (query.size ? "?" + query : "");
}

export function explorerSeedPath(route: ExplorerRoute, seed: {
  conversationId: string; assistantPartId: string; userPartId: string; agentId: string;
}) {
  const query = new URLSearchParams(route.search);
  query.delete("q");
  query.delete("page");
  query.set("source_chat_surface", "explorer");
  query.set("source_conversation_id", seed.conversationId);
  query.set("source_assistant_part_id", seed.assistantPartId);
  query.set("source_user_part_id", seed.userPartId);
  query.set("source_agent_id", seed.agentId);
  return routedViews.experiments.path + "?" + query;
}
