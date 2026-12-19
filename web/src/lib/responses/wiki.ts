import { asRecord, type ExtensibleRecord, requireString } from "./types.ts";
import { assertOnlyKeys, requireBooleanField, requireEnumField, requireExactStringField, requireIntegerField, requireNonEmptyString, requireRecordArrayField } from "./fields.ts";

export type WikiDirectoryTreeEntry = import("@es-agentflow/sdk").WikiDirectoryTreeEntryResponse;

export type WikiPageTreeEntry = import("@es-agentflow/sdk").WikiPageTreeEntryResponse;

export type WikiTreeNode = WikiDirectoryTreeEntry | WikiPageTreeEntry;

export interface CompleteWikiTreeList {
  entries: WikiTreeNode[];
  has_more: false;
  next_cursor: null;
}

export interface ContinuingWikiTreeList {
  entries: WikiTreeNode[];
  has_more: true;
  next_cursor: string;
}

export type WikiTreeList = CompleteWikiTreeList | ContinuingWikiTreeList;

export type WikiPage = import("@es-agentflow/sdk").WikiPageResponse;

export type WikiSearchMatch = import("@es-agentflow/sdk").WikiSearchMatchResponse;

export interface CompleteWikiSearchResult extends ExtensibleRecord {
  matches: WikiSearchMatch[];
  has_more: false;
  next_cursor: null;
}

export interface ContinuingWikiSearchResult extends ExtensibleRecord {
  matches: WikiSearchMatch[];
  has_more: true;
  next_cursor: string;
}

export type WikiSearchResult = CompleteWikiSearchResult | ContinuingWikiSearchResult;

export function parseWikiTreeNode(value: unknown): WikiTreeNode {
  const raw = asRecord(value, "WikiTreeNode");
  const kind = requireEnumField(raw, "kind", ["directory", "page"] as const);
  if (kind === "directory") {
    assertOnlyKeys(raw, ["kind", "path", "page_count"], "WikiDirectoryTreeEntry");
    return {
      kind,
      path: requireString(raw, "path"),
      page_count: requireIntegerField(raw, "page_count", 0),
    };
  }
  assertOnlyKeys(
    raw,
    ["kind", "path", "size_chars", "created_at", "updated_at"],
    "WikiPageTreeEntry",
  );
  return {
    kind,
    path: requireString(raw, "path"),
    size_chars: requireIntegerField(raw, "size_chars", 0),
    created_at: requireString(raw, "created_at"),
    updated_at: requireString(raw, "updated_at"),
  };
}

export function parseWikiTreeList(value: unknown): WikiTreeList {
  const raw = asRecord(value, "WikiTreeList");
  const entries = requireRecordArrayField(raw, "entries").map(parseWikiTreeNode);
  return wikiPagination(
    { has_more: raw["has_more"], next_cursor: raw["next_cursor"] },
    { entries },
  );
}

export function parseWikiPage(value: unknown): WikiPage {
  const raw = asRecord(value, "WikiPage");
  assertOnlyKeys(raw, ["path", "content", "created_at", "updated_at"], "WikiPage");
  return {
    path: requireString(raw, "path"),
    content: requireExactStringField(raw, "content"),
    created_at: requireString(raw, "created_at"),
    updated_at: requireString(raw, "updated_at"),
  };
}

export function parseWikiSearchResult(value: unknown): WikiSearchResult {
  const raw = asRecord(value, "WikiSearchResult");
  const matches = requireRecordArrayField(raw, "matches").map((match) => ({
    ...match,
    path: requireString(match, "path"),
    line_number: requireIntegerField(match, "line_number", 0),
    snippet: requireExactStringField(match, "snippet"),
    match_type: requireEnumField(match, "match_type", ["path", "content"] as const),
  }));
  return wikiPagination(raw, { matches });
}

export function wikiPagination<T extends Record<string, unknown>>(
  raw: Record<string, unknown>,
  payload: T,
): (T & { has_more: false; next_cursor: null }) | (T & { has_more: true; next_cursor: string }) {
  const hasMore = requireBooleanField(raw, "has_more");
  if (hasMore) {
    return {
      ...raw,
      ...payload,
      has_more: true,
      next_cursor: requireNonEmptyString(raw["next_cursor"], "next_cursor"),
    };
  }
  if (raw["next_cursor"] !== null) {
    throw new TypeError("next_cursor must be null when has_more is false");
  }
  return { ...raw, ...payload, has_more: false, next_cursor: null };
}
